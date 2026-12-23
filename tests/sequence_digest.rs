//! The producer owns ordering. The oracle must expose every emitted operation.

use hoglint_facts::link::answer::{FileWork, Segment, Write, encode, output_digest, pass};
use hoglint_facts::link::intern::Interner;
use hoglint_facts::link::resolve::Ent;

#[test]
fn a_real_sequence_write_survives_normalization() {
    let mut it = Interner::new();
    let module = it.intern("fixture");
    let left = it.intern("LEFT");
    let right = it.intern("RIGHT");
    let item = Some(Ent {
        m: module,
        s: it.intern("Item"),
    });
    let digest = |work: &FileWork| output_digest(&it, "fixture.py", module, work);
    let mut work = FileWork::default();
    work.segments.push(Segment {
        pass: pass::SEQUENCES,
        ops: vec![
            Write::Bound(module, right),
            Write::Sequence(module, left, vec![item, None]),
        ],
        rows: (0, 0),
    });
    let original = digest(&work);
    let journal = encode(&it, "fixture.py", module, &work);
    work.segments[0].ops.swap(0, 1);
    assert_ne!(original, digest(&work));
    assert_ne!(journal, encode(&it, "fixture.py", module, &work));

    let original = digest(&work);
    work.segments[0].ops[0] = Write::Sequence(module, left, vec![None, item]);
    assert_ne!(original, digest(&work));
    work.segments[0]
        .ops
        .push(Write::Sequence(module, left, vec![item, None]));
    let forward = digest(&work);
    work.segments[0].ops.swap(0, 2);
    assert_ne!(forward, digest(&work));
}
