"""Internal evidence assertions for migrated SDK integration tests."""


def native_sample(sample):
    """Inspect retained codec evidence without restoring public payload fields."""
    return getattr(sample, "_source", sample)


def projected_joints(snapshot, store):
    """Request the optional joint projection of this exact cache revision."""
    from linkerbot_hand.api._projections import project_snapshot

    return project_snapshot(snapshot, store._current.capabilities).joints
