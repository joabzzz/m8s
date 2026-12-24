//! Explicit node entrypoint. Owner signing keys and account credentials are never
//! loaded here. The launching owner must already hold durable cleanup custody.
use iroh::endpoint::{AfterHandshakeOutcome, Connection, EndpointHooks};
use m8s_agent::{
    Effect, Outcome,
    node::{
        MeshLaunch,
        runtime::{RuntimePlan, accept_owner_and_run},
    },
    supervisor::{TeardownDriver, worker::WorkerTeardown},
};
use m8s_bootstrap::{
    BOOT_ALPN, BootNonce, CONTROL_ALPN, EndpointId, Redemption,
    mp001::{Mp001CertificateVerifier, Mp001TrustPin},
};
use m8s_provider::vast::{
    provision_protocol::{API_PORT, CONSOLE_PORT, CONTROL_BIND},
    readonly::destroy::ScopedDestroyHttps,
};
use m8s_secrets::SecretValue;
use serde::Deserialize;
use std::{
    fs::{self, OpenOptions},
    io::{Read, Write},
    net::SocketAddr,
    num::NonZeroU64,
    os::fd::AsFd,
    os::unix::{
        fs::{MetadataExt, OpenOptionsExt},
        net::UnixStream,
    },
    path::{Path, PathBuf},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use zeroize::Zeroizing;

#[path = "listeners.rs"]
mod listeners;

type Result<T> = std::result::Result<T, &'static str>;
const REFUSED: &str = "secure Vast node refused; owner cleanup remains required";

// This endpoint is only for bootstrap and control. MeshLLM runs a separate
// endpoint with its own certificate policy. Never admit a control delegate,
// even if a future bootstrap bundle contains an expanded ACL.
#[derive(Debug)]
struct OwnerOnly(EndpointId);

impl OwnerOnly {
    fn authorize(&self, peer: EndpointId) -> AfterHandshakeOutcome {
        if peer == self.0 {
            AfterHandshakeOutcome::Accept
        } else {
            AfterHandshakeOutcome::Reject {
                error_code: 1u32.into(),
                reason: b"refused".to_vec(),
            }
        }
    }
}

impl EndpointHooks for OwnerOnly {
    async fn after_handshake(&self, connection: &Connection) -> AfterHandshakeOutcome {
        self.authorize(EndpointId(*connection.remote_id().as_bytes()))
    }
}

// Public launch policy only. Nonce, node key and provider key are separate inputs.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Config {
    schema: String,
    instance_id: NonZeroU64,
    container_id: String,
    image_sha256: String,
    owner_endpoint: String,
    owner_signing_key: String,
    mesh_owner_id: String,
    owner_address: SocketAddr,
    bind_address: SocketAddr,
    trust: mesh_llm_identity::TrustStore,
    program: PathBuf,
    gguf: Option<PathBuf>,
    material_root: PathBuf,
    model: String,
    heartbeat_ttl_seconds: u64,
    max_lifetime_seconds: i64,
    port: u16,
    console_port: u16,
}
impl Config {
    fn valid_model_source(&self) -> bool {
        match &self.gguf {
            Some(path) => {
                path.is_absolute()
                    && path.extension().and_then(|v| v.to_str()) == Some("gguf")
                    && path.file_stem().and_then(|v| v.to_str()) == Some(self.model.as_str())
                    && !self.model.contains("-of-")
                    && self
                        .model
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
            }
            None => [
                m8s_provider::vast::provision_protocol::FLINT_MODEL_REF,
                m8s_provider::vast::provision_protocol::QWEN38_MODEL_REF,
            ]
            .contains(&self.model.as_str()),
        }
    }

    fn validate(&self) -> Result<(EndpointId, Mp001TrustPin)> {
        if self.schema != "m8s.vast-node/v1"
            || self.container_id != self.instance_id.to_string()
            || self.container_id.is_empty()
            || self.container_id.len() > 128
            || !self
                .container_id
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"-_".contains(&b))
            || self.owner_address.port() == 0
            || self.owner_address.ip().is_unspecified()
            || self.owner_address.ip().is_multicast()
            || self.bind_address != CONTROL_BIND.parse::<SocketAddr>().map_err(|_| REFUSED)?
            || self.max_lifetime_seconds <= 0
            || self.max_lifetime_seconds > 1800
            || self.heartbeat_ttl_seconds == 0
            || self.heartbeat_ttl_seconds > self.max_lifetime_seconds as u64
            || self.port != API_PORT
            || self.console_port != CONSOLE_PORT
            || !self.valid_model_source()
            || self.model.is_empty()
            || self.model.len() > 128
            || !self.program.is_absolute()
            || !self.material_root.is_absolute()
        {
            return Err(REFUSED);
        }
        decode32(self.image_sha256.as_bytes())?;
        let owner = EndpointId(*decode32(self.owner_endpoint.as_bytes())?);
        let pin = Mp001TrustPin::new(owner, *decode32(self.owner_signing_key.as_bytes())?)
            .map_err(|_| REFUSED)?;
        // Never pass an independently chosen --trust-owner to the native child.
        if self.mesh_owner_id != pin.owner_id()
            || self
                .trust
                .trusted_owners
                .iter()
                .any(|entry| entry.owner_id != pin.owner_id())
        {
            return Err(REFUSED);
        }
        Ok((owner, pin))
    }
}
fn decode32(value: &[u8]) -> Result<Zeroizing<[u8; 32]>> {
    if value.len() != 64 {
        return Err(REFUSED);
    }
    let mut output = Zeroizing::new([0; 32]);
    let nibble = |b| match b {
        b'0'..=b'9' => Ok(b - b'0'),
        b'a'..=b'f' => Ok(b - b'a' + 10),
        _ => Err(REFUSED),
    };
    for (i, pair) in value.as_chunks::<2>().0.iter().enumerate() {
        output[i] = nibble(pair[0])? * 16 + nibble(pair[1])?;
    }
    Ok(output)
}
fn private_input(path: &Path, limit: usize) -> Result<SecretValue> {
    if !path.is_absolute() || path.canonicalize().map_err(|_| REFUSED)? != path {
        return Err(REFUSED);
    }
    let parent = path.parent().ok_or(REFUSED)?;
    let parent_meta = fs::symlink_metadata(parent).map_err(|_| REFUSED)?;
    if !parent_meta.is_dir()
        || parent_meta.uid() != nix::unistd::Uid::effective().as_raw()
        || parent_meta.mode() & 0o7777 != 0o700
    {
        return Err(REFUSED);
    }
    let parent_file = fs::File::open(parent).map_err(|_| REFUSED)?;
    m8s_secrets::check_no_extended_acl(&parent_file).map_err(|_| REFUSED)?;
    let mut file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
        .map_err(|_| REFUSED)?;
    let before = file.metadata().map_err(|_| REFUSED)?;
    if !before.is_file()
        || before.uid() != nix::unistd::Uid::effective().as_raw()
        || before.mode() & 0o7777 != 0o600
        || before.nlink() != 1
        || before.len() > limit as u64
    {
        return Err(REFUSED);
    }
    m8s_secrets::check_no_extended_acl(&file).map_err(|_| REFUSED)?;
    let mut bytes = Zeroizing::new(Vec::new());
    (&mut file)
        .take((limit + 1) as u64)
        .read_to_end(&mut bytes)
        .map_err(|_| REFUSED)?;
    let after = file.metadata().map_err(|_| REFUSED)?;
    let current = fs::symlink_metadata(path).map_err(|_| REFUSED)?;
    let identity = |m: &fs::Metadata| {
        (
            m.dev(),
            m.ino(),
            m.mode(),
            m.uid(),
            m.nlink(),
            m.len(),
            m.mtime(),
            m.mtime_nsec(),
        )
    };
    if bytes.len() > limit
        || identity(&before) != identity(&after)
        || identity(&before) != identity(&current)
    {
        return Err(REFUSED);
    }
    Ok(SecretValue::new(std::mem::take(&mut *bytes)))
}
fn clock() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .ok()
        .and_then(|d| i64::try_from(d.as_secs()).ok())
        .unwrap_or(i64::MAX)
}

fn announce(stage: &'static [u8]) -> Result<()> {
    let mut output = std::io::stdout().lock();
    output.write_all(stage).map_err(|_| REFUSED)?;
    output.flush().map_err(|_| REFUSED)
}

// The SSH receiver passes a single, already connected local socket on stdin.
// Read without stdio buffering so no duplicate secret is left in a global buffer.
fn read_credential(mut source: impl Read + Write) -> Result<SecretValue> {
    source.write_all(&[1]).map_err(|_| REFUSED)?;
    let mut bytes = Zeroizing::new(Vec::with_capacity(4097));
    source
        .take(4097)
        .read_to_end(&mut bytes)
        .map_err(|_| REFUSED)?;
    if bytes.is_empty() || bytes.len() > 4096 || !bytes.iter().all(|b| (33..=126).contains(b)) {
        return Err(REFUSED);
    }
    Ok(SecretValue::new(std::mem::take(&mut *bytes)))
}

#[cfg(target_os = "linux")]
fn protect_agent() -> Result<()> {
    // Never expose provider memory to same-UID native children through ptrace
    // or /proc. This flag has to be set AFTER the receiver execs the agent.
    use nix::sys::prctl;
    if nix::unistd::Uid::effective().as_raw() != 65532
        || !prctl::get_no_new_privs().map_err(|_| REFUSED)?
        || std::env::var_os("CONTAINER_API_KEY").is_some()
    {
        return Err(REFUSED);
    }
    prctl::set_dumpable(false).map_err(|_| REFUSED)
}

#[cfg(not(target_os = "linux"))]
fn protect_agent() -> Result<()> {
    Err(REFUSED)
}

pub(super) fn run() -> Result<()> {
    let paths: Vec<_> = std::env::args_os().skip(2).collect();
    if paths.len() != 3 {
        return Err("usage: m8s-agent --vast-node CONFIG NONCE_FILE NODE_KEY_FILE");
    }
    protect_agent()?;
    let mut config: Config =
        serde_json::from_slice(private_input(Path::new(&paths[0]), 65536)?.expose())
            .map_err(|_| REFUSED)?;
    let (owner, pin) = config.validate()?;
    announce(m8s_provider::vast::provision_protocol::CONFIG)?;
    let supplied_id = std::env::var("CONTAINER_ID").map_err(|_| REFUSED)?;
    if supplied_id != config.instance_id.to_string() {
        return Err(REFUSED);
    }
    let nonce = private_input(Path::new(&paths[1]), 32)?;
    let nonce_bytes = Zeroizing::new(<[u8; 32]>::try_from(nonce.expose()).map_err(|_| REFUSED)?);
    let node_key_path = PathBuf::from(&paths[2]);
    let encoded_key = private_input(&node_key_path, 65)?;
    let encoded_key = std::str::from_utf8(encoded_key.expose())
        .map_err(|_| REFUSED)?
        .trim();
    let node_key = decode32(encoded_key.as_bytes())?;
    let secret_key = iroh::SecretKey::from_bytes(&node_key);
    let node = EndpointId(*secret_key.public().as_bytes());
    if node == owner {
        return Err(REFUSED);
    }
    let verifier = Mp001CertificateVerifier::new(pin, std::mem::take(&mut config.trust))
        .map_err(|_| REFUSED)?;
    let channel = UnixStream::from(
        std::io::stdin()
            .as_fd()
            .try_clone_to_owned()
            .map_err(|_| REFUSED)?,
    );
    channel
        .set_read_timeout(Some(Duration::from_secs(5)))
        .map_err(|_| REFUSED)?;
    let credential = read_credential(channel)?;
    announce(m8s_provider::vast::provision_protocol::IDENTITY)?;
    let mut provider = ScopedDestroyHttps::new(config.instance_id, move || {
        Ok(SecretValue::new(credential.expose().to_vec()))
    })
    .map_err(|_| REFUSED)?;
    // A valid exact-ID observation is required before asserting credential
    // presence. This is not a cryptographic proof of delete permission.
    if provider.confirm_absent().map_err(|_| REFUSED)?.is_some() {
        return Err(REFUSED);
    }
    announce(m8s_provider::vast::provision_protocol::PROVIDER)?;
    let mut driver = WorkerTeardown::spawn(move |effect| match effect {
        Effect::Drain => Outcome::Success, // Supervisor separately reaps the child.
        Effect::Wipe => Outcome::Failure, // Ephemeral filesystem removal needs provider destruction.
        Effect::Destroy => {
            if provider.destroy().is_ok() {
                Outcome::Success
            } else {
                Outcome::Failure
            }
        }
        Effect::ConfirmAbsent => match provider.confirm_absent() {
            Ok(Some(_)) => Outcome::ConfirmedAbsent,
            _ => Outcome::Failure, // Revoked instance key cannot certify owner-visible absence.
        },
    })
    .map_err(|_| REFUSED)?;
    let result = run_supervised(
        config,
        node_key_path,
        secret_key,
        node,
        owner,
        verifier,
        BootNonce::new(*nonce_bytes),
        &mut driver,
    );
    // Keep this process alive for bounded queued cleanup even after bind/start
    // failure. Independent owner cleanup must survive this process's termination.
    let deadline = Instant::now() + Duration::from_secs(25);
    let mut acknowledged = false;
    while Instant::now() < deadline {
        if !acknowledged {
            acknowledged = driver.perform(Effect::Destroy) == Outcome::Success;
        }
        if driver.perform(Effect::ConfirmAbsent) == Outcome::ConfirmedAbsent {
            return result;
        }
        std::thread::sleep(Duration::from_secs(3));
    }
    Err(REFUSED)
}

// No relay registration competing with the native mesh endpoint using the
// same certified node identity.
async fn bind_control(
    secret_key: iroh::SecretKey,
    owner: EndpointId,
    address: SocketAddr,
) -> Result<iroh::Endpoint> {
    iroh::Endpoint::builder(iroh::endpoint::presets::Minimal)
        .secret_key(secret_key)
        .hooks(OwnerOnly(owner))
        .clear_ip_transports()
        .bind_addr(address)
        .map_err(|_| REFUSED)?
        .clear_relay_transports()
        .clear_address_lookup()
        .alpns(vec![BOOT_ALPN.to_vec(), CONTROL_ALPN.to_vec()])
        .bind()
        .await
        .map_err(|_| REFUSED)
}

#[allow(clippy::too_many_arguments)]
fn run_supervised(
    config: Config,
    node_key: PathBuf,
    secret_key: iroh::SecretKey,
    node: EndpointId,
    owner: EndpointId,
    verifier: Mp001CertificateVerifier,
    nonce: BootNonce,
    driver: &mut WorkerTeardown,
) -> Result<()> {
    let signals = super::termination::ShutdownSignals::install()?;
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|_| REFUSED)?;
    runtime.block_on(async {
        if signals.requested() {
            return Err(REFUSED);
        }
        listeners::check().await?;
        let binding = bind_control(secret_key, owner, config.bind_address);
        let endpoint = tokio::time::timeout(Duration::from_secs(10), binding)
            .await
            .map_err(|_| REFUSED)??;
        announce(m8s_provider::vast::provision_protocol::LISTENING)?;
        let owner_address =
            iroh::EndpointAddr::new(iroh::PublicKey::from_bytes(&owner.0).map_err(|_| REFUSED)?)
                .with_ip_addr(config.owner_address);
        let request = Redemption {
            nonce,
            instance_id: config.instance_id.to_string(),
            container_id: config.container_id,
            node,
            image_sha256: *decode32(config.image_sha256.as_bytes())?,
            self_destruct_present: true,
        };
        // Null-gguf nodes must have a pinned size/digest; unknown refs never serve.
        let model_pin = match config.gguf {
            Some(_) => None,
            None => Some(
                m8s_provider::vast::provision_protocol::pinned_model(&config.model)
                    .map(|(bytes, sha256)| m8s_agent::node::model::ModelPin { bytes, sha256 })
                    .ok_or(REFUSED)?,
            ),
        };
        let plan = RuntimePlan {
            material_root: &config.material_root,
            launch: MeshLaunch {
                program: config.program,
                gguf: config.gguf,
                node_key,
                owner,
                node,
                mesh_owner_id: config.mesh_owner_id,
                model: config.model,
                heartbeat_ttl_seconds: config.heartbeat_ttl_seconds,
                port: config.port,
                console_port: config.console_port,
                model_pin,
            },
            verifier: &verifier,
            max_lifetime_seconds: config.max_lifetime_seconds,
            native_id_timeout: Duration::from_secs(10),
            cleanup_timeout: Duration::from_secs(30),
        };
        let result = accept_owner_and_run(
            &endpoint,
            owner_address,
            request,
            plan,
            driver,
            async {
                let shutdown = async {
                    while !signals.requested() {
                        tokio::time::sleep(Duration::from_millis(25)).await;
                    }
                };
                let exposure = async {
                    loop {
                        tokio::time::sleep(Duration::from_secs(1)).await;
                        if listeners::check().await.is_err() {
                            eprintln!("m8s native diagnostic: node-policy-error");
                            return;
                        }
                    }
                };
                tokio::select! { () = shutdown => (), () = exposure => () }
            },
            clock,
        )
        .await
        .map_err(|error| {
            let label = match error {
                m8s_agent::node::Error::Policy => "node-policy-error",
                m8s_agent::node::Error::NativeId => "node-id-error",
                m8s_agent::node::Error::Material => "node-material-error",
                m8s_agent::node::Error::Certificate => "node-certificate-error",
            };
            eprintln!("m8s native diagnostic: {label}");
            REFUSED
        });
        let _ = tokio::time::timeout(Duration::from_secs(5), endpoint.close()).await;
        result.map(|_| ())
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{io::Write, os::unix::fs::DirBuilderExt};

    #[test]
    fn broker_credential_is_bounded_and_never_trimmed() {
        let (mut broker, agent) = UnixStream::pair().unwrap();
        broker.write_all(b"synthetic-only").unwrap();
        broker.shutdown(std::net::Shutdown::Write).unwrap();
        assert_eq!(read_credential(agent).unwrap().expose(), b"synthetic-only");
        let mut request = Vec::new();
        broker.read_to_end(&mut request).unwrap();
        assert_eq!(request, [1]);
        let exchange = |data: &[u8]| {
            let (mut broker, agent) = UnixStream::pair().unwrap();
            broker.write_all(data).unwrap();
            broker.shutdown(std::net::Shutdown::Write).unwrap();
            read_credential(agent)
        };
        assert!(exchange(&[b'x'; 4096]).is_ok());
        for invalid in [
            b"".as_slice(),
            b"key\n",
            b"two words",
            &[0xff],
            &[b'x'; 4097],
        ] {
            assert_eq!(exchange(invalid).err(), Some(REFUSED));
        }
    }

    #[test]
    fn private_inputs_reject_aliases_permissions_and_oversize() {
        let root = std::env::temp_dir().canonicalize().unwrap().join(format!(
            "m8s-node-input-{}-{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::DirBuilder::new().mode(0o700).create(&root).unwrap();
        struct Cleanup(PathBuf);
        impl Drop for Cleanup {
            fn drop(&mut self) {
                let _ = fs::remove_dir_all(&self.0);
            }
        }
        let _cleanup = Cleanup(root.clone());
        let path = root.join("synthetic-input");
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)
            .unwrap();
        file.write_all(b"synthetic-only").unwrap();
        drop(file);
        assert_eq!(
            private_input(&path, 64).unwrap().expose(),
            b"synthetic-only"
        );
        assert!(private_input(&path, 1).is_err());
        let link = root.join("symlink");
        std::os::unix::fs::symlink(&path, &link).unwrap();
        assert!(private_input(&link, 64).is_err());
        let hardlink = root.join("hardlink");
        fs::hard_link(&path, &hardlink).unwrap();
        assert!(private_input(&path, 64).is_err());
        fs::remove_file(hardlink).unwrap();
        let public = root.join("public-input");
        OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o644)
            .open(&public)
            .unwrap();
        assert!(private_input(&public, 64).is_err());
        assert!(private_input(&root, 64).is_err());
    }
    fn valid() -> Config {
        Config {
            schema: "m8s.vast-node/v1".into(),
            instance_id: NonZeroU64::new(42).unwrap(),
            container_id: "42".into(),
            image_sha256: "11".repeat(32),
            owner_endpoint: "22".repeat(32),
            owner_signing_key: "ea4a6c63e29c520abef5507b132ec5f9954776aebebe7b92421eea691446d22c"
                .into(),
            mesh_owner_id: "fe812c12f3ab4ce6ac5db69ac352f906cb1b11ef43fb33e252ef7ff552263889"
                .into(),
            owner_address: "192.0.2.1:1234".parse().unwrap(),
            bind_address: "0.0.0.0:40100".parse().unwrap(),
            trust: Default::default(),
            program: "/opt/mesh/mesh-llm".into(),
            gguf: Some("/models/qwen.gguf".into()),
            material_root: "/run/m8s/material".into(),
            model: "qwen".into(),
            heartbeat_ttl_seconds: 30,
            max_lifetime_seconds: 600,
            port: 9337,
            console_port: 3131,
        }
    }
    #[test]
    fn trusted_config_limits_are_checked_without_io() {
        assert!(valid().validate().is_ok());
        for mutate in [
            (|c: &mut Config| c.max_lifetime_seconds = 1801) as fn(&mut Config),
            |c| c.heartbeat_ttl_seconds = 601,
            |c| c.owner_address = "0.0.0.0:1234".parse().unwrap(),
            |c| c.owner_address = "192.0.2.1:0".parse().unwrap(),
            |c| c.owner_endpoint = "XX".repeat(32),
            |c| c.program = "mesh-llm".into(),
            |c| c.port = 2222,
            |c| c.console_port = 2222,
            |c| c.bind_address = "0.0.0.0:7000".parse().unwrap(),
            |c| c.mesh_owner_id = "44".repeat(32),
            |c| c.trust.add_trusted_owner("44".repeat(32), None),
            |c| c.container_id = "43".into(),
            |c| c.model = "other-model".into(),
            |c| c.schema = "unknown".into(),
        ] {
            let mut config = valid();
            mutate(&mut config);
            assert!(config.validate().is_err());
        }
    }
    #[test]
    fn control_hook_only_accepts_the_pinned_client() {
        let (owner, _) = valid().validate().unwrap();
        let hook = OwnerOnly(owner);
        assert!(matches!(
            hook.authorize(owner),
            AfterHandshakeOutcome::Accept
        ));
        let mut other = owner;
        other.0[31] ^= 1;
        assert!(matches!(
            hook.authorize(other),
            AfterHandshakeOutcome::Reject { .. }
        ));
    }

    #[tokio::test(flavor = "current_thread")]
    #[cfg_attr(not(target_os = "linux"), ignore = "requires UDP loopback and netmon")]
    async fn vast_control_rejects_third_endpoint_on_both_protocols() {
        tokio::time::timeout(Duration::from_secs(20), async {
            let local: SocketAddr = "127.0.0.1:0".parse().unwrap();
            let node_key = iroh::SecretKey::from_bytes(&[1; 32]);
            let owner_key = iroh::SecretKey::from_bytes(&[2; 32]);
            let node_id = EndpointId(*node_key.public().as_bytes());
            let owner_id = EndpointId(*owner_key.public().as_bytes());
            let node = bind_control(node_key, owner_id, local).await.unwrap();
            let owner = bind_control(owner_key, node_id, local).await.unwrap();
            let stranger = bind_control(iroh::SecretKey::from_bytes(&[3; 32]), node_id, local)
                .await
                .unwrap();
            let addr = iroh::EndpointAddr::new(node.id()).with_ip_addr(node.bound_sockets()[0]);
            for alpn in [BOOT_ALPN, CONTROL_ALPN] {
                for peer in [&stranger, &owner] {
                    let (client, server) = tokio::join!(peer.connect(addr.clone(), alpn), async {
                        node.accept().await.unwrap().await
                    });
                    if peer.id() == owner.id() {
                        assert_eq!(server.unwrap().remote_id(), owner.id());
                        assert_eq!(client.unwrap().remote_id(), node.id());
                    } else {
                        assert!(matches!(
                            server,
                            Err(iroh::endpoint::ConnectingError::LocallyRejected { .. })
                        ));
                    }
                }
            }
        })
        .await
        .unwrap();
    }

    #[test]
    fn key_encoding_is_exact_and_error_is_static() {
        assert_eq!(*decode32("01".repeat(32).as_bytes()).unwrap(), [1; 32]);
        for encoded in ["", "00", &"GG".repeat(32), &"01".repeat(33)] {
            assert_eq!(decode32(encoded.as_bytes()).err(), Some(REFUSED));
        }
    }
    #[test]
    fn config_refuses_secret_or_unknown_fields() {
        let value = serde_json::json!({
            "schema":"m8s.vast-node/v1", "instance_id":42, "container_id":"42",
            "image_sha256":"11".repeat(32), "owner_endpoint":"22".repeat(32),
            "owner_signing_key":"33".repeat(32), "mesh_owner_id":"44".repeat(32),
            "owner_address":"192.0.2.1:1234", "bind_address":"0.0.0.0:7000",
            "trust":mesh_llm_identity::TrustStore::default(), "program":"/opt/mesh/mesh-llm",
            "gguf":"/models/qwen.gguf", "material_root":"/run/m8s/material", "model":"qwen",
            "heartbeat_ttl_seconds":30, "max_lifetime_seconds":600, "port":8080, "console_port":8081
        });
        assert!(serde_json::from_value::<Config>(value.clone()).is_ok());
        for field in [
            "api_key",
            "owner_private_key",
            "nonce",
            "disable_tls",
            "skip_verification",
        ] {
            let mut bad = value.clone();
            bad[field] = serde_json::json!("synthetic-only");
            assert!(serde_json::from_value::<Config>(bad).is_err());
        }
    }
}
