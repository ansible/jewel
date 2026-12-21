"""Query and memory budgets for role assignment migration."""

import tracemalloc
from unittest.mock import Mock, patch

import pytest
from ansible_base.rbac.models import RoleDefinition

from aap_gateway_api.management.commands._migrate_service_data.cursor_store import CursorStore
from aap_gateway_api.management.commands._migrate_service_data.role_assignments import ResolvedAssignment
from aap_gateway_api.management.commands.migrate_service_data import Command as MigrateCommand


def _make_remote_assignment(
    assignment_type,
    actor_ansible_id,
    role_name,
    pk=None,
    content_type=None,
    object_ansible_id=None,
    object_id=None,
):
    """Build a dict matching the service API assignment response format."""
    d = {
        f"{assignment_type}_ansible_id": actor_ansible_id,
        "role_definition": role_name,
        "content_type": content_type or "",
        "object_ansible_id": object_ansible_id,
        "object_id": object_id,
    }
    if pk is not None:
        d["id"] = pk
    return d


def _make_cmd():
    cmd = MigrateCommand()
    cmd.stdout = Mock()
    cmd.stderr = Mock()
    cmd._progress_thresholds = {}
    return cmd


def _create_test_data(user_count, org_count):
    """Create users and orgs for scaling tests. Returns (users, orgs, role_definition)."""
    from django.contrib.auth import get_user_model

    from aap_gateway_api.models import Organization

    User = get_user_model()

    users = [User.objects.create(username=f"perf-user-{i:04d}") for i in range(user_count)]
    orgs = [Organization.objects.create(name=f"perf-org-{i:04d}") for i in range(org_count)]

    from ansible_base.rbac.models import DABContentType

    org_ct = DABContentType.objects.get_for_model(Organization)
    rd, _ = RoleDefinition.objects.get_or_create(
        name="Organization Admin",
        defaults={"managed": True, "content_type": org_ct},
    )

    return users, orgs, rd


def _build_assignments(actors, orgs, count, assignment_type='user', role_name='Organization Admin', start=0):
    """Build mock assignment results distributing actors across orgs."""
    results = []
    for i in range(start, start + count):
        actor = actors[i % len(actors)]
        org = orgs[i % len(orgs)]
        results.append(
            _make_remote_assignment(
                assignment_type,
                str(actor.resource.ansible_id),
                role_name,
                pk=i + 1,
                content_type="shared.organization",
                object_ansible_id=str(org.resource.ansible_id),
            )
        )
    return results


@pytest.mark.django_db
@pytest.mark.parametrize('assignment_type, role_name', [('user', 'Organization Admin'), ('team', 'Organization Member')])
def test_assignment_page_query_budget(assignment_type, role_name):
    """A full page stays within budget with real writes and auditing.

    RBAC recomputation is deferred (recompute=False) to the single final pass
    the migration runs per service, so it is not part of the per-page count.
    """
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from aap_gateway_api.models import Team
    from aap_gateway_api.utils.jwt_cache import JWTSessionCache

    page_size = 200
    cmd = _make_cmd()
    users, orgs, _ = _create_test_data(user_count=page_size if assignment_type == 'user' else 0, org_count=10)
    actors = users
    if assignment_type == 'team':
        actors = [Team.objects.create(name=f'perf-team-{index:04d}', organization=orgs[index % len(orgs)]) for index in range(page_size)]
    else:
        JWTSessionCache.set(users[0].pk, 'cached-jwt')

    results = _build_assignments(actors, orgs, page_size, assignment_type=assignment_type, role_name=role_name)

    with CaptureQueriesContext(connection) as queries:
        created = cmd._bulk_resolve_and_create_page(results, assignment_type)

    assert created == page_size
    assert len(queries) <= 75, f'Expected at most 75 queries for {page_size} {assignment_type} assignments, got {len(queries)}'
    if users:
        assert JWTSessionCache.get(users[0].pk) is None


def test_gateway_object_fetches_once_per_content_type():
    """A mixed page performs one bulk fetch per local content type, never per assignment."""
    first_model = Mock()
    second_model = Mock()
    first_content_type = Mock(pk=1, is_remote=False)
    second_content_type = Mock(pk=2, is_remote=False)
    first_content_type.model_class.return_value = first_model
    second_content_type.model_class.return_value = second_model
    first_model._default_manager.filter.return_value = []
    second_model._default_manager.filter.return_value = []

    page = [ResolvedAssignment(Mock(content_type=first_content_type), "actor", str(index), None) for index in range(10)] + [
        ResolvedAssignment(Mock(content_type=second_content_type), "actor", str(index), None) for index in range(10)
    ]

    MigrateCommand._fetch_object_instances(page)

    first_model._default_manager.filter.assert_called_once()
    second_model._default_manager.filter.assert_called_once()


# =============================================================================
# Memory — bounded by page size, not total record count
# =============================================================================


def _measure_pagination_memory(users, orgs, num_assignments, page_size=50):
    """Run _paginate_and_create with lazily produced pages and measure memory."""
    cmd = _make_cmd()
    cmd.BIG_PAGE_FILTERS = {"page_size": str(page_size)}
    next_index = 0

    def fake_list(filters=None):
        nonlocal next_index
        page = _build_assignments(users, orgs, min(page_size, num_assignments - next_index), start=next_index) if next_index < num_assignments else []
        for offset, item in enumerate(page, start=next_index + 1):
            item["id"] = offset
        next_index += len(page)
        resp = Mock(status_code=200)
        resp.json.return_value = {"results": page, "count": num_assignments}
        return resp

    cursor = CursorStore("perf-test", "user", log_fn=cmd._log)

    import gc

    tracemalloc.start()
    snapshot_before = tracemalloc.take_snapshot()

    cmd._paginate_and_create(fake_list, "user", [], cursor)

    # collect transient garbage first so the measurement reflects memory the
    # pagination genuinely retains, not garbage awaiting collection
    gc.collect()
    snapshot_after = tracemalloc.take_snapshot()
    tracemalloc.stop()

    stats = snapshot_after.compare_to(snapshot_before, "lineno")
    return sum(s.size_diff for s in stats if s.size_diff > 0)


@pytest.mark.django_db
def test_pagination_memory_scales_linearly_with_distinct_targets():
    """Pagination retains only page data plus object roles for final recompute.

    The final recomputation intentionally retains one object-role ID per
    distinct target, so 4x unique targets may use roughly 4x retained memory,
    but must not grow superlinearly or retain every source page.
    """
    users, orgs, _ = _create_test_data(user_count=500, org_count=2000)

    mem_500 = _measure_pagination_memory(users, orgs, num_assignments=500)
    mem_2000 = _measure_pagination_memory(users, orgs, num_assignments=2000)

    ratio = mem_2000 / max(mem_500, 1)
    assert ratio < 5.0, (
        f"Memory scaled {ratio:.1f}x for 4x distinct targets — expected linear growth. 500 items: {mem_500:,} bytes, 2000 items: {mem_2000:,} bytes"
    )


def _create_unique_data(tag, user_count, org_count):
    """Create uniquely-named users and orgs so parallel runs stay isolated."""
    from ansible_base.rbac.models import DABContentType, RoleDefinition

    from aap_gateway_api.models import Organization, User

    users = [User.objects.create(username=f"perf-{tag}-user-{i:04d}") for i in range(user_count)]
    orgs = [Organization.objects.create(name=f"perf-{tag}-org-{i:04d}") for i in range(org_count)]

    org_ct = DABContentType.objects.get_for_model(Organization)
    rd, _ = RoleDefinition.objects.get_or_create(name="Organization Admin", defaults={"managed": True, "content_type": org_ct})
    return users, orgs, rd


@pytest.mark.django_db
def test_distinct_target_page_query_budget():
    """A page targeting 200 distinct organizations stays within budget.

    Every assignment targets a different organization, so each row creates
    its own ObjectRole and evaluation set — the worst case for per-target
    evaluation work. The single final RBAC recomputation pass is included
    in the count.
    """
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    page_size = 200
    cmd = _make_cmd()
    cmd.BIG_PAGE_FILTERS = {"page_size": str(page_size)}
    users, orgs, _ = _create_unique_data("distinct", user_count=page_size, org_count=page_size)
    results = _build_assignments(users, orgs, page_size)

    page_iter = iter([results, []])

    def fake_list(filters=None):
        page = next(page_iter)
        resp = Mock(status_code=200)
        resp.json.return_value = {"results": page, "count": len(results)}
        return resp

    cursor = CursorStore("perf-distinct", "user", log_fn=cmd._log)

    with CaptureQueriesContext(connection) as queries:
        created = cmd._paginate_and_create(fake_list, "user", [], cursor)
        cmd._recompute_rbac_state("perf-distinct", created)

    assert created == page_size
    # Composition: ~30 queries for the page write itself, plus the single
    # final recomputation pass, whose evaluation collector runs one
    # child-team lookup per distinct organization target (Organization
    # Admin carries member_team). Linear in distinct targets, never
    # multiplied by page count.
    assert len(queries) <= 250, f"Expected at most 250 queries for {page_size} distinct-target assignments, got {len(queries)}"


@pytest.mark.django_db
def test_recompute_runs_once_regardless_of_page_count():
    """The RBAC recomputation pass runs once per service, not once per page.

    200 assignments migrated as 2 pages and again (on separate data) as 8
    pages: every per-page writer call defers recomputation, and the final
    compute_team_member_roles + recompute_role_evaluations pass runs exactly
    once in both cases. Extra pages only add their fetch/resolution overhead,
    which bounds the query growth with page count.
    """
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from aap_gateway_api.management.commands._migrate_service_data import role_assignments as role_module

    real_give = role_module.bulk_give_permissions
    real_team_roles = role_module.compute_team_member_roles
    real_recompute = role_module.recompute_role_evaluations

    def run(tag, page_size):
        cmd = _make_cmd()
        cmd.BIG_PAGE_FILTERS = {"page_size": str(page_size)}
        users, orgs, _ = _create_unique_data(tag, user_count=200, org_count=10)
        results = _build_assignments(users, orgs, 200)
        pages = [results[i : i + page_size] for i in range(0, len(results), page_size)]
        page_iter = iter(pages + [[]])

        def fake_list(filters=None):
            page = next(page_iter)
            resp = Mock(status_code=200)
            resp.json.return_value = {"results": page, "count": len(results)}
            return resp

        cursor = CursorStore(f"perf-cadence-{tag}", "user", log_fn=cmd._log)
        with (
            patch.object(role_module, "bulk_give_permissions", side_effect=real_give) as mock_give,
            patch.object(role_module, "compute_team_member_roles", side_effect=real_team_roles) as mock_team_roles,
            patch.object(role_module, "recompute_role_evaluations", side_effect=real_recompute) as mock_recompute,
            CaptureQueriesContext(connection) as queries,
        ):
            created = cmd._paginate_and_create(fake_list, "user", [], cursor)
            cmd._recompute_rbac_state(f"perf-cadence-{tag}", created)
        return created, len(queries), mock_give, mock_team_roles, mock_recompute

    created_2p, queries_2p, give_2p, team_2p, eval_2p = run("two-page", page_size=100)
    created_8p, queries_8p, give_8p, team_8p, eval_8p = run("eight-page", page_size=25)

    assert created_2p == created_8p == 200

    # writer runs once per page, always deferring recomputation
    assert give_2p.call_count == 2
    assert give_8p.call_count == 8
    for call_obj in give_2p.call_args_list + give_8p.call_args_list:
        assert call_obj[1]["recompute"] is False

    # the recomputation pass runs exactly once per service in both runs
    assert team_2p.call_count == team_8p.call_count == 1
    assert eval_2p.call_count == eval_8p.call_count == 1

    # extra pages add only their per-page fetch/resolution overhead
    per_page_allowance = 30
    assert queries_8p - queries_2p <= 6 * per_page_allowance, (
        f"8 pages used {queries_8p} queries vs {queries_2p} for 2 pages — per-page overhead exceeded {per_page_allowance} queries"
    )
