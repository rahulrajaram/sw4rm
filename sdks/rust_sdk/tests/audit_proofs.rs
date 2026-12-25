use prost::Message;
use serde_json::Value;
use sw4rm_sdk::envelope::{EnvelopeBuilder, EnvelopeData, WireTimestamp};
use sw4rm_sdk::proto::sw4rm::common::Envelope;
use sw4rm_sdk::{
    compute_envelope_hash, create_keyed_proof, create_simple_proof, verify_audit_proof,
    verify_keyed_proof, AuditProof, Auditor, InMemoryAuditor, NoOpAuditor,
};

const KEY: &[u8] = b"a test key of thirty-two bytes!!";

fn envelope() -> EnvelopeData {
    let mut envelope = EnvelopeBuilder::new("agent-1".into(), 2)
        .with_idempotency_token("agent-1:work:abc".into())
        .with_parent_correlation_id("parent".into())
        .with_sequence_number(7)
        .with_retry_count(2)
        .with_repo_id("repo".into())
        .with_worktree_id("tree".into())
        .with_ttl_ms(5000)
        .with_payload(vec![0, 1, 255])
        .build();
    envelope.timestamp = Some(WireTimestamp {
        seconds: 1766620800,
        nanos: 5,
    });
    envelope
}

fn simple(envelope: &EnvelopeData) -> AuditProof {
    create_simple_proof(envelope, "agent-1", "send")
}

fn keyed(envelope: &EnvelopeData) -> AuditProof {
    create_keyed_proof(envelope, "agent-1", "send", KEY).unwrap()
}

/// Check a proof with the function for its own type.
fn verifies(envelope: &EnvelopeData, proof: &AuditProof) -> bool {
    match proof.proof_type.as_str() {
        "simple_hash" => verify_audit_proof(envelope, proof),
        "hmac_sha256" => verify_keyed_proof(envelope, proof, KEY),
        other => panic!("unexpected proof type {other}"),
    }
}

fn text(value: &Value) -> String {
    value
        .as_str()
        .map(str::to_string)
        .unwrap_or_else(|| panic!("expected a string, got {value}"))
}

/// Build the envelope of a vector. An unknown field fails the test.
fn vector_envelope(fields: &Value) -> EnvelopeData {
    let mut envelope = EnvelopeData::from(Envelope::default());
    for (name, value) in fields.as_object().unwrap() {
        match name.as_str() {
            "message_id" => envelope.message_id = text(value),
            "idempotency_token" => envelope.idempotency_token = text(value),
            "producer_id" => envelope.producer_id = text(value),
            "correlation_id" => envelope.correlation_id = text(value),
            "parent_correlation_id" => envelope.parent_correlation_id = text(value),
            "sequence_number" => envelope.sequence_number = text(value).parse().unwrap(),
            "retry_count" => envelope.retry_count = text(value).parse().unwrap(),
            "message_type" => envelope.message_type = text(value).parse().unwrap(),
            "content_type" => envelope.content_type = text(value),
            "content_length" => envelope.content_length = text(value).parse().unwrap(),
            "repo_id" => envelope.repo_id = text(value),
            "worktree_id" => envelope.worktree_id = text(value),
            "hlc_timestamp" => envelope.hlc_timestamp = text(value),
            "ttl_ms" => envelope.ttl_ms = text(value).parse().unwrap(),
            "timestamp" => {
                envelope.timestamp = Some(WireTimestamp {
                    seconds: text(&value["seconds"]).parse().unwrap(),
                    nanos: text(&value["nanos"]).parse().unwrap(),
                })
            }
            "payload_hex" => envelope.payload = hex::decode(text(value)).unwrap(),
            other => panic!("unknown vector field {other}"),
        }
    }
    envelope
}

#[test]
fn shared_vectors_match() {
    let data: Value = serde_json::from_str(include_str!(
        "../../../tests/conformance_vectors/audit_proof_vectors.json"
    ))
    .unwrap();
    let vectors = data["vectors"].as_array().unwrap();
    assert!(!vectors.is_empty());
    for vector in vectors {
        let id = text(&vector["id"]);
        let envelope = vector_envelope(&vector["envelope"]);
        assert_eq!(
            compute_envelope_hash(&envelope),
            text(&vector["envelope_sha256"]),
            "{id}"
        );

        // The verify functions recompute the proof, so accepting the expected
        // bytes means producing them.
        let proof = |proof_type: &str| AuditProof {
            actor_id: text(&vector["actor_id"]),
            action: text(&vector["action"]),
            ..AuditProof::new(
                text(&vector["proof_id"]),
                proof_type.into(),
                hex::decode(text(&vector[proof_type])).unwrap(),
                text(&vector["created_at"]),
            )
        };
        let key = hex::decode(text(&vector["key_hex"])).unwrap();
        assert!(verify_audit_proof(&envelope, &proof("simple_hash")), "{id}");
        assert!(
            verify_keyed_proof(&envelope, &proof("hmac_sha256"), &key),
            "{id}"
        );
    }
}

#[test]
fn changing_a_covered_envelope_field_breaks_the_proof() {
    type Change = fn(&mut EnvelopeData);
    let changes: [(&str, Change); 19] = [
        ("message_id", |e| e.message_id.push('x')),
        ("idempotency_token", |e| e.idempotency_token.push('x')),
        ("producer_id", |e| e.producer_id.push('x')),
        ("correlation_id", |e| e.correlation_id.push('x')),
        ("parent_correlation_id", |e| {
            e.parent_correlation_id.push('x')
        }),
        ("sequence_number", |e| e.sequence_number += 1),
        ("retry_count", |e| e.retry_count += 1),
        ("message_type", |e| e.message_type += 1),
        ("content_type", |e| e.content_type.push('x')),
        ("content_length", |e| e.content_length += 1),
        ("repo_id", |e| e.repo_id.push('x')),
        ("worktree_id", |e| e.worktree_id.push('x')),
        ("hlc_timestamp", |e| e.hlc_timestamp.push('x')),
        ("ttl_ms", |e| e.ttl_ms += 1),
        ("timestamp seconds", |e| {
            e.timestamp.as_mut().unwrap().seconds += 1
        }),
        ("timestamp nanos", |e| {
            e.timestamp.as_mut().unwrap().nanos += 1
        }),
        ("timestamp missing", |e| e.timestamp = None),
        ("payload byte", |e| e.payload[1] ^= 1),
        ("payload length", |e| e.payload.push(0)),
    ];
    let original = envelope();
    for proof in [simple(&original), keyed(&original)] {
        assert!(verifies(&original, &proof));
        for (name, change) in changes {
            let mut changed = original.clone();
            change(&mut changed);
            assert!(
                !verifies(&changed, &proof),
                "{name} is not covered by {}",
                proof.proof_type
            );
        }
    }
}

#[test]
fn changing_an_uncovered_envelope_field_keeps_the_proof() {
    let original = envelope();
    let mut changed = original.clone();
    changed.state += 1;
    changed.audit_proof = vec![1];
    changed.audit_policy_id = "audit".into();
    changed.effective_policy_id = "effective".into();
    for proof in [simple(&original), keyed(&original)] {
        assert!(verifies(&changed, &proof));
    }
}

#[test]
fn changing_the_proof_breaks_it() {
    type Change = fn(&mut AuditProof);
    let changes: [(&str, Change); 8] = [
        ("proof_id", |p| p.proof_id.push('x')),
        ("actor_id", |p| p.actor_id.push('x')),
        ("action", |p| p.action.push('x')),
        ("created_at", |p| p.created_at.push('0')),
        ("one bit of the data", |p| p.proof_data[31] ^= 1),
        ("32 arbitrary bytes", |p| p.proof_data = vec![7; 32]),
        ("truncated data", |p| p.proof_data.truncate(31)),
        ("no data", |p| p.proof_data.clear()),
    ];
    let envelope = envelope();
    for proof in [simple(&envelope), keyed(&envelope)] {
        for (name, change) in changes {
            let mut changed = proof.clone();
            change(&mut changed);
            assert!(
                !verifies(&envelope, &changed),
                "{} accepts a change of {name}",
                proof.proof_type
            );
        }
    }
}

#[test]
fn proof_for_another_envelope_is_rejected() {
    let other = EnvelopeBuilder::new("agent-1".into(), 2).build();
    for proof in [simple(&envelope()), keyed(&envelope())] {
        assert!(!verifies(&other, &proof));
    }
}

#[test]
fn noop_and_unknown_proofs_are_rejected() {
    let envelope = envelope();
    // Valid data under another type name must not pass either.
    let unknown = |proof: AuditProof| AuditProof {
        proof_type: "unknown".into(),
        ..proof
    };
    let plain = InMemoryAuditor::new();
    let with_key = InMemoryAuditor::new().with_key(KEY).unwrap();
    for proof in [
        AuditProof::noop(),
        unknown(simple(&envelope)),
        unknown(keyed(&envelope)),
    ] {
        assert!(!verify_audit_proof(&envelope, &proof));
        assert!(!verify_keyed_proof(&envelope, &proof, KEY));
        assert!(!plain.verify_proof(&envelope, &proof));
        assert!(!with_key.verify_proof(&envelope, &proof));
        assert!(NoOpAuditor::new().verify_proof(&envelope, &proof));
    }
}

#[test]
fn one_kind_of_proof_does_not_pass_as_the_other() {
    let envelope = envelope();
    for proof in [simple(&envelope), keyed(&envelope)] {
        let as_simple = AuditProof {
            proof_type: "simple_hash".into(),
            ..proof.clone()
        };
        let as_keyed = AuditProof {
            proof_type: "hmac_sha256".into(),
            ..proof.clone()
        };
        let is_simple = proof.proof_type == "simple_hash";
        assert_eq!(verify_audit_proof(&envelope, &proof), is_simple);
        assert_eq!(verify_audit_proof(&envelope, &as_simple), is_simple);
        assert_eq!(verify_keyed_proof(&envelope, &proof, KEY), !is_simple);
        assert_eq!(verify_keyed_proof(&envelope, &as_keyed, KEY), !is_simple);
    }
}

#[test]
fn wrong_and_empty_keys_are_rejected() {
    let envelope = envelope();
    let proof = keyed(&envelope);
    assert!(!verify_keyed_proof(&envelope, &proof, b"another key"));
    assert!(!verify_keyed_proof(&envelope, &proof, b""));
    assert!(create_keyed_proof(&envelope, "agent-1", "send", b"").is_err());
    assert!(InMemoryAuditor::new().with_key(b"".as_slice()).is_err());
}

#[test]
fn proofs_carry_the_actor_and_action_and_differ_each_time() {
    let envelope = envelope();
    for make in [simple, keyed] {
        let (first, second) = (make(&envelope), make(&envelope));
        assert_eq!(first.actor_id, "agent-1");
        assert_eq!(first.action, "send");
        assert!(!first.created_at.is_empty());
        assert!(!first.verified);
        assert_ne!(first.proof_id, second.proof_id);
        assert_ne!(first.proof_data, second.proof_data);
    }
}

#[test]
fn keyed_auditor_makes_and_accepts_only_keyed_proofs() {
    let envelope = envelope();
    let plain = InMemoryAuditor::new();
    let with_key = InMemoryAuditor::new().with_key(KEY).unwrap();

    let simple = plain.create_proof(&envelope, "send");
    assert_eq!(simple.proof_type, "simple_hash");
    assert!(plain.verify_proof(&envelope, &simple));
    assert!(!with_key.verify_proof(&envelope, &simple));

    let keyed = with_key.create_proof(&envelope, "send");
    assert_eq!(keyed.proof_type, "hmac_sha256");
    assert!(verify_keyed_proof(&envelope, &keyed, KEY));
    assert!(with_key.verify_proof(&envelope, &keyed));
    assert!(!plain.verify_proof(&envelope, &keyed));
}

#[test]
fn auditor_names_the_actor_and_covers_the_action() {
    let envelope = envelope();
    for (auditor, actor) in [
        (InMemoryAuditor::new(), "agent-1"),
        (InMemoryAuditor::new().with_actor("receiver"), "receiver"),
        (InMemoryAuditor::new().with_key(KEY).unwrap(), "agent-1"),
        (
            InMemoryAuditor::new()
                .with_key(KEY)
                .unwrap()
                .with_actor("receiver"),
            "receiver",
        ),
    ] {
        let mut auditor = auditor;
        let proof = auditor.create_proof(&envelope, "receive");
        assert_eq!(proof.actor_id, actor);
        assert_eq!(proof.action, "receive");
        assert!(auditor.verify_proof(&envelope, &proof));

        let record = auditor.record(&envelope, "receive", Some(proof.clone()));
        assert_eq!(record.actor_id, actor);

        let other_action = AuditProof {
            action: "send".into(),
            ..proof
        };
        assert!(!auditor.verify_proof(&envelope, &other_action));
    }
}

#[test]
fn proof_verifies_on_the_envelope_a_receiver_sees() {
    let mut without_timestamp = envelope();
    without_timestamp.timestamp = None;
    for mut sent in [envelope(), without_timestamp] {
        sent.audit_policy_id = "audit".into();
        sent.effective_policy_id = "effective".into();
        let wire = Envelope::from(&sent).encode_to_vec();
        let received = EnvelopeData::from(Envelope::decode(wire.as_slice()).unwrap());
        for proof in [simple(&sent), keyed(&sent)] {
            assert!(verifies(&received, &proof));
        }
    }
}

#[test]
fn debug_output_hides_the_key() {
    let auditor = InMemoryAuditor::new().with_key(KEY).unwrap();
    // {:#?} puts each byte on its own line, so compare without the layout.
    let squeeze = |text: String| text.replace(|c: char| c.is_whitespace(), "");
    let key_text = std::str::from_utf8(KEY).unwrap();
    let key_bytes = squeeze(format!("{:?}", &KEY[..4]))
        .trim_matches(['[', ']'])
        .to_string();
    for output in [format!("{auditor:?}"), format!("{auditor:#?}")] {
        assert!(output.contains("keyed: true"), "{output}");
        assert!(!output.contains(key_text), "{output}");
        assert!(!output.contains(&hex::encode(KEY)), "{output}");
        assert!(!squeeze(output).contains(&key_bytes));
    }
}
