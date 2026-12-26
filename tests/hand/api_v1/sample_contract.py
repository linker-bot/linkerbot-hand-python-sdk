"""Internal evidence assertions for migrated SDK integration tests."""


def native_sample(sample):
    """Inspect retained codec evidence without restoring public payload fields."""
    return getattr(sample, "_source", sample)


def projected_joints(snapshot, store):
    """Request the optional joint projection of this exact cache revision."""
    from linkerbot_hand.api._projections import project_snapshot

    return project_snapshot(snapshot, store._current.capabilities).joints


def assert_force_matches_payloads(sample, payloads):
    """Compare the selected public quantities with independent protocol decoding."""
    from linkerbot_hand.protocols.hop.sensors import decode_tactile_fields

    observed = native_sample(sample).sensor_metadata
    expected = []
    for info, payload in zip(observed, payloads, strict=True):
        fields = (
            decode_tactile_fields(info.field_descriptors, payload) if payload else ()
        )
        values = {}
        for field in fields:
            name = field.semantic.lower()
            values[name] = values.get(name, ()) + field.values
        expected.append(values)
    assert sample.fields
    for field in sample.fields:
        assert field.raw == tuple(values.get(field.name) for values in expected)
