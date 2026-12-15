//! Duplicate object key detection.
//!
//! `serde_json` keeps the last value when an object repeats a key inside
//! free-form maps such as `plugins[].config`, and RFC 8259 leaves duplicate
//! keys undefined. The gateway rejects them everywhere so every tool reading
//! the document sees the same configuration.

use std::collections::HashSet;
use std::fmt;

use serde::de::{DeserializeSeed, Deserializer, MapAccess, SeqAccess, Visitor};

use crate::error::escape_token;

/// Returns the JSON pointer of the first repeated object key, if any.
/// Public so other documents of the gateway (the managed bootstrap) apply
/// the same rule.
pub fn find_duplicate_key(bytes: &[u8]) -> Result<Option<String>, serde_json::Error> {
    let mut found = None;
    let mut de = serde_json::Deserializer::from_slice(bytes);
    Walk {
        pointer: String::new(),
        found: &mut found,
    }
    .deserialize(&mut de)?;
    de.end()?;
    Ok(found)
}

struct Walk<'a> {
    pointer: String,
    found: &'a mut Option<String>,
}

impl<'de> DeserializeSeed<'de> for Walk<'_> {
    type Value = ();

    fn deserialize<D: Deserializer<'de>>(self, deserializer: D) -> Result<(), D::Error> {
        deserializer.deserialize_any(self)
    }
}

impl<'de> Visitor<'de> for Walk<'_> {
    type Value = ();

    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("any JSON value")
    }

    fn visit_bool<E>(self, _: bool) -> Result<(), E> {
        Ok(())
    }
    fn visit_i64<E>(self, _: i64) -> Result<(), E> {
        Ok(())
    }
    fn visit_u64<E>(self, _: u64) -> Result<(), E> {
        Ok(())
    }
    fn visit_f64<E>(self, _: f64) -> Result<(), E> {
        Ok(())
    }
    fn visit_str<E>(self, _: &str) -> Result<(), E> {
        Ok(())
    }
    fn visit_unit<E>(self) -> Result<(), E> {
        Ok(())
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<(), A::Error> {
        let mut index = 0usize;
        loop {
            let pointer = format!("{}/{index}", self.pointer);
            let next = seq.next_element_seed(Walk {
                pointer,
                found: &mut *self.found,
            })?;
            if next.is_none() {
                return Ok(());
            }
            index += 1;
        }
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<(), A::Error> {
        let mut seen = HashSet::new();
        while let Some(key) = map.next_key::<String>()? {
            let pointer = format!("{}/{}", self.pointer, escape_token(&key));
            if !seen.insert(key) && self.found.is_none() {
                *self.found = Some(pointer.clone());
            }
            map.next_value_seed(Walk {
                pointer,
                found: &mut *self.found,
            })?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::find_duplicate_key;

    #[test]
    fn reports_pointer_of_second_occurrence() {
        let doc = br#"{"a":{"b":[{"c":1,"c":2}]}}"#;
        assert_eq!(find_duplicate_key(doc).unwrap(), Some("/a/b/0/c".into()));
    }

    #[test]
    fn escapes_pointer_tokens() {
        let doc = br#"{"x/y~z":1,"x/y~z":2}"#;
        assert_eq!(find_duplicate_key(doc).unwrap(), Some("/x~1y~0z".into()));
    }

    #[test]
    fn accepts_documents_without_duplicates() {
        let doc = br#"{"a":[1,2,{"b":null,"c":"d"}],"e":true}"#;
        assert_eq!(find_duplicate_key(doc).unwrap(), None);
    }

    #[test]
    fn rejects_trailing_garbage() {
        assert!(find_duplicate_key(br#"{"a":1} x"#).is_err());
    }
}
