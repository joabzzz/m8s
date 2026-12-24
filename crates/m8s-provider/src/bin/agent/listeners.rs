//! Linux container-wide TCP exposure check. Includes dynamically chosen model
//! backends, not just the two documented HTTP ports. A periodic check is a
//! teardown trigger, not an atomic bind filter or a substitute for TLS.
use super::{REFUSED, Result};
use std::{fs::File, io::Read, time::Duration};

fn check_table(table: &str, ipv6: bool) -> Result<()> {
    let mut rows = table.lines();
    let mut header = rows.next().ok_or(REFUSED)?.split_ascii_whitespace();
    if header.nth(1) != Some("local_address") || header.nth(1) != Some("st") {
        return Err(REFUSED);
    }
    for row in rows {
        let mut fields = row.split_ascii_whitespace();
        let local = fields.nth(1).ok_or(REFUSED)?;
        let state = fields.nth(1).ok_or(REFUSED)?;
        if state.len() != 2 || !state.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Err(REFUSED);
        }
        if !state.eq_ignore_ascii_case("0A") {
            continue;
        }
        // /proc/net/tcp uses native-endian 32-bit words on Linux amd64.
        let (host, port) = local.split_once(':').ok_or(REFUSED)?;
        let loopback = if ipv6 {
            host == "00000000000000000000000001000000"
        } else {
            host.len() == 8 && host.ends_with("7F") && host.bytes().all(|b| b.is_ascii_hexdigit())
        };
        let number = u16::from_str_radix(port, 16).map_err(|_| REFUSED)?;
        if !loopback || port.len() != 4 || matches!(number, 0 | 2222) {
            return Err(REFUSED);
        }
    }
    Ok(())
}

fn inspect() -> Result<()> {
    const LIMIT: u64 = 4 * 1024 * 1024;
    for (path, ipv6) in [("/proc/self/net/tcp", false), ("/proc/self/net/tcp6", true)] {
        let mut data = String::new();
        let length = File::open(path)
            .and_then(|file| file.take(LIMIT + 1).read_to_string(&mut data))
            .map_err(|_| REFUSED)?;
        if length as u64 > LIMIT {
            return Err(REFUSED);
        }
        check_table(&data, ipv6)?;
    }
    Ok(())
}

pub(super) async fn check() -> Result<()> {
    tokio::time::timeout(Duration::from_secs(2), tokio::task::spawn_blocking(inspect))
        .await
        .map_err(|_| REFUSED)?
        .map_err(|_| REFUSED)?
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn loopback_only_including_dynamic_backends_and_ipv6() {
        let table =
            |line: &str| format!("  sl  local_address rem_address st tx_queue\n   0: {line}\n");
        for local in ["0100007F:2479", "0100007F:0C3B", "0B00007F:8270"] {
            assert!(check_table(&table(&format!("{local} 00000000:0000 0A")), false).is_ok());
        }
        assert!(check_table(&table("00000000000000000000000001000000:2479 0:0 0A"), true).is_ok());
        // Existing SSH and outbound HTTPS sessions are not listeners.
        assert!(check_table(&table("010011AC:08AE 010011AC:DDDD 01"), false).is_ok());
        for local in [
            "00000000:2479",
            "010011AC:0C3B",
            "010011AC:BABA",
            "0100007F:08AE",
            "bad",
        ] {
            assert!(check_table(&table(&format!("{local} 00000000:0000 0A")), false).is_err());
        }
        assert!(check_table(&table("00000000000000000000000000000000:2479 0:0 0A"), true).is_err());
        assert!(check_table("", false).is_err());
        assert!(check_table(&table("truncated"), true).is_err());
    }
}
