//! A value packed for a store: its postcard bytes, compressed with LZ4 behind their size.

use serde::Serialize;
use serde::de::DeserializeOwned;

fn encode<T: Serialize>(value: &T) -> Result<Vec<u8>, String> {
    postcard::to_extend(value, Vec::new()).map_err(|e| e.to_string())
}

pub fn pack<T: Serialize>(value: &T) -> Result<Vec<u8>, String> {
    Ok(lz4_flex::compress_prepend_size(&encode(value)?))
}

/// The value of packed `data`, at most `limit` bytes when inflated. The size in `data` is checked
/// before it is allocated: damage can make it claim up to 4 GB.
pub fn unpack<T: DeserializeOwned>(data: &[u8], limit: usize) -> Result<T, String> {
    let (size, body) = lz4_flex::block::uncompressed_size(data).map_err(|e| e.to_string())?;
    if size > limit {
        return Err("a packed value over its size limit".to_owned());
    }
    let bytes = lz4_flex::decompress(body, size).map_err(|e| e.to_string())?;
    if bytes.len() != size {
        return Err("a packed value of another size".to_owned());
    }
    let (value, rest) = postcard::take_from_bytes(&bytes).map_err(|e| e.to_string())?;
    if !rest.is_empty() {
        return Err("bytes after a packed value".to_owned());
    }
    Ok(value)
}

#[cfg(test)]
mod tests {
    use super::{encode, pack, unpack};
    use std::collections::{BTreeMap, HashMap};

    const LIMIT: usize = 1 << 20;
    type Rows = Vec<(String, Option<u64>, BTreeMap<String, Vec<u32>>, [u8; 32])>;

    fn rows() -> Rows {
        (0..40u32)
            .map(|n| {
                let lists = [
                    (format!("list{n}"), vec![n, 1 << 20, u32::MAX]),
                    (String::new(), Vec::new()),
                ];
                let hash = (n % 2 == 0).then_some(u64::MAX - u64::from(n));
                (
                    format!("package.module{n}"),
                    hash,
                    lists.into_iter().collect(),
                    [n as u8; 32],
                )
            })
            .collect()
    }

    /// The packed form of raw postcard bytes, damaged or not.
    fn framed(bytes: &[u8]) -> Vec<u8> {
        lz4_flex::compress_prepend_size(bytes)
    }

    #[test]
    fn a_value_reads_back() {
        let packed = pack(&rows()).expect("packs");
        assert_eq!(unpack::<Rows>(&packed, LIMIT), Ok(rows()));
    }

    #[test]
    fn bytes_after_the_value_are_an_error() {
        let mut bytes = encode(&rows()).expect("encodes");
        bytes.push(0);
        assert!(unpack::<Rows>(&framed(&bytes), LIMIT).is_err());
    }

    #[test]
    fn a_cut_value_is_an_error() {
        let bytes = encode(&rows()).expect("encodes");
        for end in 0..bytes.len() {
            assert!(unpack::<Rows>(&framed(&bytes[..end]), LIMIT).is_err());
        }
        let packed = pack(&rows()).expect("packs");
        for end in 0..packed.len() {
            assert!(unpack::<Rows>(&packed[..end], LIMIT).is_err());
        }
    }

    #[test]
    fn a_size_over_the_limit_is_refused_before_it_is_allocated() {
        let packed = pack(&rows()).expect("packs");
        let size = encode(&rows()).expect("encodes").len();
        assert!(unpack::<Rows>(&packed, size).is_ok());
        assert!(unpack::<Rows>(&packed, size - 1).is_err());
        let mut hostile = packed;
        hostile[..4].copy_from_slice(&u32::MAX.to_le_bytes());
        assert!(unpack::<Rows>(&hostile, LIMIT).is_err());
    }

    #[test]
    fn a_length_the_bytes_cannot_hold_is_an_error() {
        // A length of 2^63 for a list, a text and a map, with nothing behind it.
        let length = [0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x01];
        assert!(unpack::<Vec<[u8; 32]>>(&framed(&length), LIMIT).is_err());
        assert!(unpack::<String>(&framed(&length), LIMIT).is_err());
        assert!(unpack::<HashMap<String, u64>>(&framed(&length), LIMIT).is_err());
    }

    #[test]
    fn damage_never_panics() {
        let bytes = encode(&rows()).expect("encodes");
        let packed = pack(&rows()).expect("packs");
        for at in 0..bytes.len() {
            let mut damaged = bytes.clone();
            damaged[at] ^= 0xff;
            drop(unpack::<Rows>(&framed(&damaged), LIMIT));
        }
        for at in 0..packed.len() {
            let mut damaged = packed.clone();
            damaged[at] ^= 0xff;
            drop(unpack::<Rows>(&damaged, LIMIT));
        }
    }
}
