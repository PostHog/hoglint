//! Fixed-width relations. Borrow the verified block throughout
//! the walk. Offsets and public handles are 32-bit little endian.
#[derive(Default)]
pub(super) struct Column(pub Vec<u8>);

impl Column {
    pub(super) fn append(&mut self, values: &[u32]) {
        for v in values {
            self.0.extend_from_slice(&v.to_le_bytes());
        }
    }
}
pub(super) struct View<'a>(pub &'a [u8]);
impl View<'_> {
    pub(super) fn at(&self, index: u32) -> u32 {
        let at = index as usize * 4;
        u32::from_le_bytes([self.0[at], self.0[at + 1], self.0[at + 2], self.0[at + 3]])
    }
}

/// Stable slot, source name and ordered hops.
pub(super) type Part = (u32, String, Vec<u8>);
