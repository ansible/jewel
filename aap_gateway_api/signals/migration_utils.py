def get_rollback_migration(plan):
    """Return the first migration being rolled back, or ``None``."""
    for migration, rolled_back in plan:
        if rolled_back:
            return migration
    return None
