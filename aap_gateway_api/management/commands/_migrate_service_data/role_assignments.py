import logging
import traceback
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ansible_base.lib.utils.models import cached_system_user
from ansible_base.rbac.caching import compute_team_member_roles, recompute_role_evaluations
from ansible_base.rbac.models import ObjectRole, RoleDefinition, RoleTeamAssignment, RoleUserAssignment
from ansible_base.rbac.pipeline import bulk_give_permissions
from ansible_base.resource_registry.models import Resource
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from aap_gateway_api.management.commands._migrate_service_data.cursor_store import CursorStore
from aap_gateway_api.models.service_type import DefaultServiceType
from aap_gateway_api.utils.rbac import is_global_role, is_remote_role
from aap_gateway_api.utils.uuids import is_valid_uuid

# Skip-reason keys recorded by _skip_assignment's per-cause counters. These
# strings are the observable skip-summary contract — asserted by tests and
# read from migration logs — so rename only with that in mind.
SKIP_GLOBAL_ROLE_WITH_TARGET = 'global role with target'
SKIP_UNRESOLVABLE_ACTOR = 'unresolvable actor'
SKIP_UNRESOLVABLE_OBJECT = 'unresolvable object'
SKIP_OBJECT_ROLE_WITHOUT_TARGET = 'object role without target'

logger = logging.getLogger('aap.gateway.management.commands.migrate_service_data')


def _format_pipeline_rejection(exc: ValidationError) -> str:
    """Format a DAB pipeline validation error for a readable warning."""
    detail = getattr(exc, 'detail', None)
    if detail is None:
        return f"  {exc}"
    if isinstance(detail, (list, tuple)):
        return '\n'.join(f"  {item}" for item in detail)
    if isinstance(detail, dict):
        return '\n'.join(f"  {key}: {value}" for key, value in detail.items())
    return f"  {detail}"


@dataclass(frozen=True)
class ResolvedActorReference:
    """Validated role definition and actor UUID from one source assignment."""

    role_definition: Any
    actor_ansible_id: str


@dataclass(frozen=True)
class ResolvedAssignment:
    """Validated role, actor, and optional target identifiers from one assignment.

    ``object_id`` is the Gateway primary key for locally hosted content types,
    but is the source service's primary key for remote content types.
    """

    role_definition: Any
    actor_ansible_id: str
    object_id: Optional[str]
    object_ansible_id: Optional[str]

    @property
    def content_type(self) -> Any:
        """The content type targeted by this assignment's role definition."""
        return self.role_definition.content_type

    @property
    def is_global(self) -> bool:
        """Whether this assignment's role definition applies globally."""
        return is_global_role(self.role_definition)


@dataclass(frozen=True)
class AssignmentObjectReference:
    """Stable key for an assignment target across role-assignment writers."""

    content_type_id: int
    object_id: str


@dataclass(frozen=True)
class AssignmentPageReferences:
    """Unique source identifiers needed to resolve one assignment page in bulk."""

    role_names: set[str]
    actor_ansible_ids: set[str]
    object_ansible_ids: set[str]


@dataclass
class ObjectFetchBatch:
    """Objects to fetch for one content type while resolving an assignment page."""

    content_type: Any
    object_primary_keys: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class PermissionGrant:
    """A role, actor, and optional target passed to DAB's permission pipeline."""

    role_definition: Any
    actor: Any
    content_object: Any

    def as_pipeline_tuple(self) -> tuple[Any, Any, Any]:
        """Return the tuple required by DAB's bulk permission API."""
        return self.role_definition, self.actor, self.content_object


@dataclass(frozen=True)
class AssignmentCandidate:
    """Resolved assignment context retained until a writer validates it."""

    role_definition: Any
    content_type: Any
    object_id: Optional[str]
    object_ansible_id: Optional[str]
    actor_ansible_id: str
    actor: Any
    content_object: Any


class RoleAssignmentsMixin:
    """Import service assignments through DAB so shared objects are synced by UUID.

    A page flows from source payloads through role/actor/target resolution,
    then candidate materialization, and finally DAB permission grants. Hosts
    provide ``client``, ``BIG_PAGE_FILTERS``, and ``_log``; this mixin owns
    ``skip_counters`` and the durable ``_object_roles_to_recompute`` set.
    """

    def _skip_assignment(self, reason: str, message: str) -> None:
        """Record and warn about one assignment that cannot be imported."""
        self.skip_counters[reason] += 1
        self._log(message, logging.WARNING)

    def _persist_new_pending_role_ids(self, role_ids: set) -> None:
        """Persist newly accumulated rebuild work for the active service."""
        service_slug = getattr(self, '_pending_role_rebuild_service_slug', None)
        if service_slug is not None and role_ids:
            CursorStore.record_pending_role_ids(service_slug, role_ids)

    @staticmethod
    def _get_role_definitions_to_exclude(service_type: str) -> List[str]:
        DEFAULT_EXCLUSION_SET = {'Platform Auditor', 'Organization Admin', 'Organization Member', 'Team Admin', 'Team Member'}
        ROLE_EXCLUSION_SETS = {
            DefaultServiceType.CONTROLLER.value: {},
            DefaultServiceType.HUB.value: DEFAULT_EXCLUSION_SET - {'Team Member'},
        }
        return sorted(ROLE_EXCLUSION_SETS.get(service_type, DEFAULT_EXCLUSION_SET))

    @staticmethod
    def _raise_fetch_error(response, assignment_type: str, page: int) -> None:
        """Log and raise RuntimeError for a failed assignment page fetch."""
        body_preview = ""
        try:
            body_preview = response.text[:500]
        except Exception:
            pass
        logger.warning(
            "HTTP %d fetching %s assignments page %d",
            response.status_code,
            assignment_type,
            page,
        )
        raise RuntimeError(f"Failed to fetch {assignment_type} assignments page {page}: HTTP {response.status_code}\n{body_preview}")

    def _paginate_and_create(self, list_assignments, assignment_type: str, roles_to_exclude: List[str], cursor: 'CursorStore') -> int:
        """Paginate one assignment endpoint using id__gt sliding window,
        creating assignments per page through the DAB pipeline.

        Always requests with ``id__gt=<last_pk>`` so the window slides
        forward after each batch.  This is stable against mid-run
        deletions and doubles as crash recovery since the cursor is
        persisted to the database after each page.

        Returns the number of assignments actually created — rows the
        pipeline inserted.  Idempotent re-runs return 0 because the
        pipeline skips existing rows.
        """
        created = 0
        total = None
        page_number = 0

        base_filters: Dict[str, Any] = {'order_by': 'id', 'id__gt': str(cursor.last_pk), **self.BIG_PAGE_FILTERS}
        if roles_to_exclude:
            base_filters['not__role_definition__name__in'] = ','.join(roles_to_exclude)

        progress_label = f"{assignment_type} role assignments"

        while True:
            page_number += 1
            response = list_assignments(filters=base_filters)
            if response.status_code != 200:
                self._raise_fetch_error(response, assignment_type, page_number)

            response_data = response.json()
            results = response_data.get('results') or []
            if not results:
                break

            if total is None:
                total = response_data.get('count', 0)

            created += self._bulk_resolve_and_create_page(results, assignment_type)

            if total:
                self._log_progress(progress_label, created, total)

            last_primary_key_on_page = results[-1].get('id')
            if last_primary_key_on_page is not None:
                cursor.advance(last_primary_key_on_page)
                base_filters['id__gt'] = str(last_primary_key_on_page)
            else:
                raise RuntimeError(f"API returned {assignment_type} assignment without 'id' field — cannot advance cursor")

        return created

    @staticmethod
    def _collect_unique_ids(results: List[Dict[str, Any]], actor_field: str) -> AssignmentPageReferences:
        """Extract unique role names, actor IDs, and object IDs from a results page.

        Only well-formed UUID ansible_ids are collected — malformed values
        cannot be looked up against the Resource table and would crash the
        page-level query; per-item resolution records a skip for them.
        """
        role_names: set = set()
        actor_ansible_ids: set = set()
        object_ansible_ids: set = set()

        for item in results:
            role_name = item.get('role_definition')
            if role_name:
                role_names.add(role_name)
            actor_ansible_id = item.get(actor_field)
            if is_valid_uuid(actor_ansible_id):
                actor_ansible_ids.add(str(actor_ansible_id))
            object_ansible_id = item.get('object_ansible_id')
            if is_valid_uuid(object_ansible_id):
                object_ansible_ids.add(str(object_ansible_id))

        return AssignmentPageReferences(role_names, actor_ansible_ids, object_ansible_ids)

    def _get_assignment_model(self, assignment_type: str) -> Any:
        """Return the DAB assignment model for a user or team assignment."""
        if assignment_type == 'user':
            return RoleUserAssignment
        if assignment_type == 'team':
            return RoleTeamAssignment
        raise ValueError("assignment_type must be 'user' or 'team'")

    def _get_actor_model(self, assignment_type: str) -> Any:
        """Return the Gateway model targeted by a user or team assignment."""
        assignment_model = self._get_assignment_model(assignment_type)
        return assignment_model._meta.get_field(assignment_type).related_model

    def _get_actor_instance_map(self, actor_resource_map: Dict[str, Resource], assignment_type: str) -> Dict[str, Any]:
        """Batch-fetch the gateway actor instances referenced by a page's actor resources.

        Returns a map of actor ansible_id to the imported gateway user or team
        instance. Actors whose resource row exists but whose local instance is
        missing are mapped to None and skipped item-by-item later. Resources of
        the wrong type (e.g. a team UUID on a user assignment) never reach this
        map's values: ``_resolve_role_and_actor_reference`` rejects them first, so a
        colliding pk on the actor model's table cannot resolve the wrong actor.
        """
        actor_model = self._get_actor_model(assignment_type)

        actor_primary_keys = {resource.object_id for resource in actor_resource_map.values() if resource.object_id is not None}
        actor_instances_by_primary_key = {str(actor.pk): actor for actor in actor_model.objects.filter(pk__in=actor_primary_keys)}
        return {actor_ansible_id: actor_instances_by_primary_key.get(str(resource.object_id)) for actor_ansible_id, resource in actor_resource_map.items()}

    @staticmethod
    def _get_resource_map(ansible_ids: set[str]) -> Dict[str, Resource]:
        """Fetch resources and their content types keyed by ansible ID."""
        resources = Resource.objects.filter(ansible_id__in=ansible_ids).select_related('content_type')
        return {str(resource.ansible_id): resource for resource in resources}

    def _resolve_role_and_actor_reference(
        self,
        item: Dict[str, Any],
        actor_field: str,
        assignment_type: str,
        role_map: Dict[str, Any],
        actor_resource_map: Dict[str, Any],
    ) -> ResolvedActorReference | None:
        """Run the actor-side guards for one item.

        Returns a ``ResolvedActorReference`` or ``None`` after a
        recorded skip: items with no actor or role name, an unknown role
        definition, or no actor Resource are skipped, as are resources whose
        content type is not the model this assignment type targets — the
        resource's integer object_id is looked up against the actor model's
        table, so a mismatched UUID (e.g. a team UUID on a user assignment)
        whose object_id collides with a pk in that table would resolve the
        wrong actor and grant the assignment to them.
        """
        actor_ansible_id = item.get(actor_field)
        role_name = item.get('role_definition')
        missing_fields = []
        if not actor_ansible_id:
            missing_fields.append('actor')
        if not role_name:
            missing_fields.append('role definition')
        if missing_fields:
            missing_description = ' and '.join(missing_fields)
            self._skip_assignment(
                f'missing {missing_description}',
                f"Warning: Assignment is missing {missing_description}, skipping assignment",
            )
            return None

        role_definition = role_map.get(role_name)
        if role_definition is None:
            self._skip_assignment('unknown role definition', f"Warning: Unable to find role definition '{role_name}', skipping assignment")
            return None

        actor_resource = actor_resource_map.get(str(actor_ansible_id))
        if actor_resource is None:
            self._skip_assignment(
                SKIP_UNRESOLVABLE_ACTOR,
                f"Warning: Unable to find {assignment_type} with ansible_id {actor_ansible_id}, skipping assignment",
            )
            return None

        actor_model = self._get_actor_model(assignment_type)
        resource_content_type = actor_resource.content_type
        if not self._content_type_matches(resource_content_type, actor_model._meta.app_label, actor_model._meta.model_name):
            self._skip_assignment(
                'actor type mismatch',
                f"Warning: actor with ansible_id {actor_ansible_id} is a {resource_content_type.app_label}.{resource_content_type.model} "
                f"but this assignment targets {actor_model._meta.app_label}.{actor_model._meta.model_name}, skipping assignment",
            )
            return None
        return ResolvedActorReference(role_definition=role_definition, actor_ansible_id=str(actor_ansible_id))

    def _resolve_object_target(
        self,
        item: Dict[str, Any],
        resolved_actor: ResolvedActorReference | None,
        assignment_type: str,
        object_resource_map: Dict[str, Any],
    ) -> ResolvedAssignment | None:
        """Resolve the target half of one item into a classified reference.

        Returns a ``ResolvedAssignment`` when the target is valid, or ``None``
        after a recorded skip. Remote-object roles are dispatched to
        ``_resolve_remote_object_target``; everything else resolves by UUID
        against the gateway's Resource table, or is skipped when only a raw
        ``object_id`` remains.
        """
        if resolved_actor is None:
            return None

        role_definition = resolved_actor.role_definition
        actor_ansible_id = resolved_actor.actor_ansible_id
        role_name = item.get('role_definition')
        object_ansible_id = item.get('object_ansible_id')
        object_id = item.get('object_id')
        content_type = role_definition.content_type

        if is_remote_role(role_definition):
            return self._resolve_remote_object_target(role_definition, role_name, actor_ansible_id, object_id, object_ansible_id)

        if object_ansible_id is not None:
            return self._resolve_object_by_uuid(
                role_definition,
                role_name,
                actor_ansible_id,
                assignment_type,
                object_ansible_id,
                object_resource_map,
            )

        if object_id is not None:
            if is_global_role(role_definition):
                self._skip_assignment(
                    SKIP_GLOBAL_ROLE_WITH_TARGET,
                    f"Warning: Global role '{role_name}' assignment for {assignment_type} {actor_ansible_id} "
                    f"unexpectedly carries object_id {object_id}, skipping assignment",
                )
                return None
            # A source service's primary key can refer to a different object in Gateway.
            self._skip_assignment(
                'object_id without object_ansible_id',
                f"Warning: {assignment_type} {actor_ansible_id} assignment for role '{role_name}' "
                f"has no object_ansible_id (raw object_id={object_id} cannot be resolved to a gateway "
                f"resource), skipping assignment",
            )
            return None

        if content_type is not None:
            # An object-scoped role with no object reference is a malformed
            # item — it must not fall through as a global assignment.
            self._skip_assignment(
                SKIP_OBJECT_ROLE_WITHOUT_TARGET,
                f"Warning: Role '{role_name}' requires an object but its assignment for {actor_ansible_id} has no object reference, skipping assignment",
            )
            return None
        return ResolvedAssignment(
            role_definition=role_definition,
            actor_ansible_id=actor_ansible_id,
            object_id=None,
            object_ansible_id=None,
        )

    def _resolve_remote_object_target(
        self,
        role_definition: Any,
        role_name: str,
        actor_ansible_id: str,
        object_id: Any,
        object_ansible_id: Any,
    ) -> ResolvedAssignment | None:
        """Resolve the target of one item whose role targets a remote-object type.

        Remote objects are keyed by the source service's own primary key, and
        the gateway hosts no ``Resource`` rows for them, so the payload UUID
        cannot be validated against the local registry — the source service is
        authoritative for its own objects and the UUID is persisted verbatim.
        ``_fill_missing_object_ansible_ids`` applies it after the bulk write
        (the DAB writer only derives UUIDs for gateway-hosted types); a remote
        row left NULL is skipped by JWT-claims resolution, which silently
        drops the grant at login — the customer-visible defect this closes.
        """
        if not is_remote_role(role_definition):
            self._skip_assignment(
                'non-remote role in remote resolver',
                f"Warning: Role '{role_name}' assignment for {actor_ansible_id} does not target a remote object "
                f"but was passed to the remote-object resolver, skipping assignment",
            )
            return None
        if object_id is None or object_id == '':
            self._skip_assignment(
                'remote object without object_id',
                f"Warning: Role '{role_name}' assignment for {actor_ansible_id} targets a remote object type "
                f"but carries no object_id to key the assignment, skipping assignment",
            )
            return None
        if object_ansible_id is not None and not is_valid_uuid(object_ansible_id):
            self._skip_assignment(
                'invalid object_ansible_id',
                f"Warning: Role '{role_name}' assignment for {actor_ansible_id} on remote object "
                f"{object_id} carries a malformed object_ansible_id {object_ansible_id!r}, skipping assignment",
            )
            return None
        return ResolvedAssignment(
            role_definition=role_definition,
            actor_ansible_id=actor_ansible_id,
            object_id=str(object_id),
            object_ansible_id=str(object_ansible_id) if object_ansible_id else None,
        )

    def _resolve_object_by_uuid(
        self,
        role_definition: Any,
        role_name: str,
        actor_ansible_id: str,
        assignment_type: str,
        object_ansible_id: str,
        object_resource_map: Dict[str, Any],
    ) -> ResolvedAssignment | None:
        """Resolve an item whose target is identified by object UUID.

        Only reached for gateway-hosted content types — remote-object roles
        are dispatched to ``_resolve_remote_object_target`` before this. The
        Resource must actually be the type the role targets: its integer
        object_id is used against the target model's table, so a mismatched
        UUID (e.g. a team UUID for an organization role) with a colliding pk
        would create the wrong-object assignment.
        """
        if is_global_role(role_definition):
            self._skip_assignment(
                SKIP_GLOBAL_ROLE_WITH_TARGET,
                f"Warning: Global role '{role_name}' assignment for {assignment_type} {actor_ansible_id} "
                f"unexpectedly carries object_ansible_id {object_ansible_id}, skipping assignment",
            )
            return None
        if is_remote_role(role_definition):
            self._skip_assignment(
                'remote role in gateway resolver',
                f"Warning: Role '{role_name}' assignment for {actor_ansible_id} targets a remote object "
                f"but was passed to the gateway-object resolver, skipping assignment",
            )
            return None
        if not is_valid_uuid(object_ansible_id):
            self._skip_assignment(
                'invalid object_ansible_id',
                f"Warning: Role '{role_name}' assignment for {actor_ansible_id} carries malformed object_ansible_id {object_ansible_id!r}, skipping assignment",
            )
            return None
        object_resource = object_resource_map.get(str(object_ansible_id))
        if object_resource is None:
            self._skip_assignment(
                SKIP_UNRESOLVABLE_OBJECT,
                f"Warning: Unable to find object with ansible_id {object_ansible_id}, skipping assignment",
            )
            return None
        resource_content_type = object_resource.content_type
        if not self._content_type_matches(resource_content_type, role_definition.content_type.app_label, role_definition.content_type.model):
            self._skip_assignment(
                'object type mismatch',
                f"Warning: object with ansible_id {object_ansible_id} is a {resource_content_type.app_label}.{resource_content_type.model} "
                f"but role '{role_name}' targets {role_definition.content_type.app_label}.{role_definition.content_type.model}, skipping assignment",
            )
            return None
        return ResolvedAssignment(
            role_definition=role_definition,
            actor_ansible_id=actor_ansible_id,
            object_id=str(object_resource.object_id),
            object_ansible_id=str(object_ansible_id),
        )

    @staticmethod
    def _content_type_matches(content_type: Any, app_label: str, model: str) -> bool:
        """Whether a content type is the named type.

        Compares app_label/model pairs because Resources and role definitions
        can use different content-type models.
        """
        return content_type.app_label == app_label and content_type.model == model

    def _bulk_resolve_and_create_page(self, results: List[Dict[str, Any]], assignment_type: str) -> int:
        """Resolve all assignments on a page using bulk queries and create them
        in one pass through DAB's own assignment writers.

        Returns the number of assignments actually created (rows the writers
        inserted — idempotent re-runs create nothing).
        """
        actor_field = f'{assignment_type}_ansible_id'

        page_references = self._collect_unique_ids(results, actor_field)

        role_map = {role_definition.name: role_definition for role_definition in RoleDefinition.objects.filter(name__in=page_references.role_names)}
        actor_resource_map = self._get_resource_map(page_references.actor_ansible_ids)
        object_resource_map = self._get_resource_map(page_references.object_ansible_ids)
        actor_map = self._get_actor_instance_map(actor_resource_map, assignment_type)

        resolved_page: List[ResolvedAssignment] = []
        for item in results:
            resolved_actor = self._resolve_role_and_actor_reference(item, actor_field, assignment_type, role_map, actor_resource_map)
            resolved_assignment = self._resolve_object_target(item, resolved_actor, assignment_type, object_resource_map)
            if resolved_assignment is None:
                continue
            resolved_page.append(resolved_assignment)

        # Object UUIDs from the source payload, keyed by assignment target.
        # The DAB writer only derives UUIDs for gateway-hosted content types, so
        # these are applied explicitly after the bulk write; targets whose
        # payload UUIDs conflict are dropped by the helper.
        payload_object_ansible_ids, resolved_page = self._resolve_payload_object_ansible_ids(resolved_page)

        object_instances_by_reference = self._fetch_object_instances(resolved_page)
        candidates = self._build_creation_candidates(resolved_page, actor_map, object_instances_by_reference, assignment_type)

        object_assignments_created = self._bulk_create_object_assignments_via_dab(candidates, assignment_type, payload_object_ansible_ids)
        global_assignments_created = self._create_global_assignments(candidates, assignment_type)
        return object_assignments_created + global_assignments_created

    def _resolve_payload_object_ansible_ids(
        self, resolved_page: List[ResolvedAssignment]
    ) -> tuple[Dict[AssignmentObjectReference, str], List[ResolvedAssignment]]:
        """Index payload object UUIDs by assignment target, dropping conflicts.

        Returns the UUID map and the resolved page minus assignments whose
        target carries conflicting payload UUIDs — a target mapped to two
        different UUIDs cannot be resolved to either, so its assignments are
        skipped with a warning.
        """
        payload_object_ansible_ids, conflicting_targets = self._index_payload_object_ansible_ids(resolved_page)
        if not conflicting_targets:
            return payload_object_ansible_ids, resolved_page
        return payload_object_ansible_ids, self._drop_conflicting_assignments(resolved_page, conflicting_targets)

    @staticmethod
    def _index_payload_object_ansible_ids(
        resolved_page: List[ResolvedAssignment],
    ) -> tuple[Dict[AssignmentObjectReference, str], set[AssignmentObjectReference]]:
        """Build the target → payload-UUID map, discarding conflicted targets.

        A target mapped to two different payload UUIDs cannot be resolved to
        either, so its map entry is dropped and the target is reported for
        downstream assignment filtering.
        """
        payload_object_ansible_ids: Dict[AssignmentObjectReference, str] = {}
        conflicting_targets: set[AssignmentObjectReference] = set()
        for resolved_assignment in resolved_page:
            if resolved_assignment.object_ansible_id is None or resolved_assignment.object_id is None:
                continue
            target = AssignmentObjectReference(resolved_assignment.content_type.pk, resolved_assignment.object_id)
            existing_uuid = payload_object_ansible_ids.setdefault(target, resolved_assignment.object_ansible_id)
            if existing_uuid != resolved_assignment.object_ansible_id:
                conflicting_targets.add(target)
        for target in conflicting_targets:
            payload_object_ansible_ids.pop(target, None)
        return payload_object_ansible_ids, conflicting_targets

    def _drop_conflicting_assignments(
        self,
        resolved_page: List[ResolvedAssignment],
        conflicting_targets: set[AssignmentObjectReference],
    ) -> List[ResolvedAssignment]:
        """Filter out assignments whose target carries conflicting payload UUIDs.

        Each dropped assignment is recorded as a skip with a warning.
        """
        valid_resolved_page: List[ResolvedAssignment] = []
        for resolved_assignment in resolved_page:
            if resolved_assignment.content_type is None or resolved_assignment.object_id is None:
                valid_resolved_page.append(resolved_assignment)
                continue
            target = AssignmentObjectReference(resolved_assignment.content_type.pk, resolved_assignment.object_id)
            if target in conflicting_targets:
                self._skip_assignment(
                    'conflicting object_ansible_id',
                    f"Warning: assignment target {target.content_type_id}:{target.object_id} has conflicting object_ansible_id values, skipping assignment",
                )
                continue
            valid_resolved_page.append(resolved_assignment)
        return valid_resolved_page

    @staticmethod
    def _fetch_object_instances(resolved_page: List[ResolvedAssignment]) -> Dict[AssignmentObjectReference, Any]:
        """Materialize the gateway-hosted objects a resolved page references, in bulk.

        Objects are fetched per content type in one query each. Remote objects
        are omitted — they become RemoteObject stand-ins later, as no local
        rows exist for them.
        """
        objects_to_fetch: Dict[int, ObjectFetchBatch] = {}
        for resolved_assignment in resolved_page:
            content_type = resolved_assignment.content_type
            if content_type is not None and not content_type.is_remote and resolved_assignment.object_id is not None:
                fetch_batch = objects_to_fetch.setdefault(content_type.pk, ObjectFetchBatch(content_type))
                fetch_batch.object_primary_keys.add(resolved_assignment.object_id)

        object_instances_by_reference: Dict[AssignmentObjectReference, Any] = {}
        for fetch_batch in objects_to_fetch.values():
            model_class = fetch_batch.content_type.model_class()
            for model_instance in model_class._default_manager.filter(pk__in=list(fetch_batch.object_primary_keys)):
                assignment_object_reference = AssignmentObjectReference(fetch_batch.content_type.pk, str(model_instance.pk))
                object_instances_by_reference[assignment_object_reference] = model_instance
        return object_instances_by_reference

    def _build_creation_candidates(
        self,
        resolved_page: List[ResolvedAssignment],
        actor_map: Dict[str, Any],
        object_instances_by_reference: Dict[AssignmentObjectReference, Any],
        assignment_type: str,
    ) -> List[AssignmentCandidate]:
        """Build writer-ready candidates from one page of resolved assignments.

        An assignment needs a locally materialized actor before either writer
        can process it, so assignments whose actor resource has no local actor
        row are skipped here. Object targets are materialized from the page's
        bulk-fetched instance map for Gateway-hosted types, or as lightweight
        ``RemoteObject`` stand-ins for remote types. A missing local object is
        retained as ``None``: the object-assignment writer owns that contract
        check and records the precise skip reason.
        """
        candidates = []
        remote_object_classes: Dict[int, Any] = {}
        for resolved_assignment in resolved_page:
            actor = actor_map.get(resolved_assignment.actor_ansible_id)
            if actor is None:
                self._skip_assignment(
                    SKIP_UNRESOLVABLE_ACTOR,
                    f"Warning: Unable to resolve {assignment_type} with ansible_id {resolved_assignment.actor_ansible_id}, skipping assignment",
                )
                continue

            content_object = None
            if not resolved_assignment.is_global and resolved_assignment.object_id is not None:
                if resolved_assignment.content_type.is_remote:
                    content_object = self._create_remote_content_object(
                        resolved_assignment.content_type,
                        resolved_assignment.object_id,
                        remote_object_classes,
                    )
                else:
                    assignment_object_reference = AssignmentObjectReference(
                        resolved_assignment.content_type.pk,
                        resolved_assignment.object_id,
                    )
                    content_object = object_instances_by_reference.get(assignment_object_reference)
            candidates.append(
                AssignmentCandidate(
                    role_definition=resolved_assignment.role_definition,
                    content_type=resolved_assignment.content_type,
                    object_id=resolved_assignment.object_id,
                    object_ansible_id=resolved_assignment.object_ansible_id,
                    actor_ansible_id=resolved_assignment.actor_ansible_id,
                    actor=actor,
                    content_object=content_object,
                )
            )
        return candidates

    @staticmethod
    def _create_remote_content_object(content_type, object_id, remote_object_classes):
        """Create an in-memory stand-in for a remote assignment target."""
        remote_object_class = remote_object_classes.get(content_type.pk)
        if remote_object_class is None:
            remote_object_class = content_type.model_class()
            remote_object_classes[content_type.pk] = remote_object_class
        return remote_object_class(content_type=content_type, object_id=object_id)

    @cached_system_user()
    def _create_global_assignments(self, candidates: List[AssignmentCandidate], assignment_type: str) -> int:
        """Create only valid global assignments from the complete candidate set."""
        created_after = timezone.now()
        created = 0
        for candidate in candidates:
            role_definition = candidate.role_definition
            if not is_global_role(role_definition):
                continue
            if candidate.object_id is not None or candidate.object_ansible_id is not None:
                self._skip_assignment(
                    SKIP_GLOBAL_ROLE_WITH_TARGET,
                    f"Warning: global role '{role_definition.name}' assignment for {assignment_type} {candidate.actor_ansible_id} "
                    f"unexpectedly carries an object reference, skipping assignment",
                )
                continue
            assignment = role_definition.give_global_permission(candidate.actor)
            created += assignment.created >= created_after
        return created

    def _fill_missing_object_ansible_ids(
        self,
        created_assignments: list[RoleUserAssignment | RoleTeamAssignment],
        known_object_ansible_ids: Dict[AssignmentObjectReference, str],
        assignment_type: str,
    ) -> None:
        """Persist object UUIDs from the source payload that the DAB writer left NULL.

        The writer resolves ``object_ansible_id`` from the local Resource
        table, which only covers content types hosted by this gateway.
        Remote-object assignments that arrived with a UUID would otherwise
        persist NULL. Both newly-created rows and pre-existing rows matching
        this page's target references are repaired, so an idempotent rerun
        heals rows written NULL by an earlier run.
        """
        assignment_model = self._get_assignment_model(assignment_type)
        assignments_by_primary_key = {assignment.pk: assignment for assignment in created_assignments}
        target_ids_by_content_type: Dict[int, set[str]] = {}
        for target in known_object_ansible_ids:
            target_ids_by_content_type.setdefault(target.content_type_id, set()).add(target.object_id)
        for content_type_id, object_ids in target_ids_by_content_type.items():
            for assignment in assignment_model.objects.filter(
                content_type_id=content_type_id,
                object_id__in=object_ids,
                object_ansible_id__isnull=True,
            ):
                assignments_by_primary_key.setdefault(assignment.pk, assignment)

        updates = []
        for assignment in assignments_by_primary_key.values():
            if assignment.object_ansible_id is not None or assignment.content_type_id is None:
                continue
            assignment_target = AssignmentObjectReference(assignment.content_type_id, str(assignment.object_id))
            ansible_id = known_object_ansible_ids.get(assignment_target)
            if ansible_id is not None:
                assignment.object_ansible_id = ansible_id
                updates.append(assignment)
        if updates:
            assignment_model.objects.bulk_update(updates, ['object_ansible_id'])

    @cached_system_user()
    def _bulk_create_object_assignments_via_dab(
        self,
        candidates: List[AssignmentCandidate],
        assignment_type: str,
        payload_object_ansible_ids: Optional[Dict[AssignmentObjectReference, str]] = None,
    ) -> int:
        """Create only valid object assignments through the DAB writer.

        Reuse the system user for audit logging. Rejected batches are isolated
        by binary-splitting: valid halves stay bulk writes and only the failing
        records fall out, so one bad item costs O(log n) extra writer calls
        instead of n. Return the number of newly inserted rows.
        ``payload_object_ansible_ids`` maps an assignment target reference to
        the object UUID from the source payload; UUIDs the writer could not
        derive (remote-object types) are filled onto the persisted rows.

        The writer is invoked with ``recompute=False``: its per-call RBAC
        recomputation expands ancestor and descendent roles per call, so
        running it once per page would redo work for roles shared across
        pages, growing superlinearly with page count. The affected object
        roles accumulate on ``_object_roles_to_recompute`` and
        ``migrate_role_assignments`` runs a single recomputation pass per
        service once all pages are written.
        """
        permission_grants: List[PermissionGrant] = []
        for candidate in candidates:
            role_definition = candidate.role_definition
            if is_global_role(role_definition):
                continue
            if candidate.content_object is None:
                if candidate.content_type is None or candidate.object_id is None:
                    self._skip_assignment(
                        SKIP_OBJECT_ROLE_WITHOUT_TARGET,
                        f"Warning: object-scoped role '{role_definition.name}' assignment for {assignment_type} "
                        f"{candidate.actor_ansible_id} unexpectedly has no object reference, skipping assignment",
                    )
                else:
                    self._skip_assignment(
                        SKIP_UNRESOLVABLE_OBJECT,
                        f"Warning: Unable to find {candidate.content_type.app_label}.{candidate.content_type.model} "
                        f"with id {candidate.object_id} for role '{role_definition.name}' "
                        f"({assignment_type} {candidate.actor_ansible_id}), skipping assignment",
                    )
                continue
            permission_grants.append(PermissionGrant(role_definition, candidate.actor, candidate.content_object))

        if not permission_grants:
            return 0

        permissions_field = f'{assignment_type}_permissions'
        created_after = timezone.now()
        persisted_assignments = self._grant_permissions_with_rejection_splitting(permission_grants, permissions_field, assignment_type)
        created_assignments = [assignment for assignment in persisted_assignments if assignment.created >= created_after]

        if payload_object_ansible_ids:
            self._fill_missing_object_ansible_ids(persisted_assignments, payload_object_ansible_ids, assignment_type)
        return len(created_assignments)

    def _grant_permissions_with_rejection_splitting(
        self,
        permission_grants: List[PermissionGrant],
        permissions_field: str,
        assignment_type: str,
    ) -> list:
        """Write permission grants through DAB, splitting batches the writer rejects.

        A ValidationError carrying one bad record rejects the whole batch, so
        on rejection the batch is halved and each half retried recursively
        until only the rejected record(s) remain — bulk semantics are kept
        for everything that is valid. DAB returns only newly created
        assignments; idempotent grants are omitted from the result.
        """
        if not hasattr(self, '_object_roles_to_recompute'):
            self._object_roles_to_recompute = set()
        role_ids_before_call = set(self._object_roles_to_recompute)

        try:
            pipeline_permissions = [permission_grant.as_pipeline_tuple() for permission_grant in permission_grants]
            created_assignments = list(
                bulk_give_permissions(
                    **{
                        permissions_field: pipeline_permissions,
                        'recompute': False,
                        'affected_role_ids': self._object_roles_to_recompute,
                    }
                )
            )
            self._persist_new_pending_role_ids(self._object_roles_to_recompute - role_ids_before_call)
            return created_assignments
        except ValidationError as exc:
            if len(permission_grants) == 1:
                self._skip_assignment(
                    'rejected by RBAC pipeline',
                    f"Warning: {assignment_type} assignment for role '{permission_grants[0].role_definition.name}' rejected by the RBAC pipeline:\n"
                    f"{_format_pipeline_rejection(exc)}\nSkipping assignment",
                )
                return []
            split_index = len(permission_grants) // 2
            self._log(
                f"RBAC pipeline rejected a batch of {len(permission_grants)} {assignment_type} assignments; "
                f"splitting the batch to isolate the rejected record(s):\n{_format_pipeline_rejection(exc)}",
                logging.DEBUG,
            )
            return self._grant_permissions_with_rejection_splitting(
                permission_grants[:split_index], permissions_field, assignment_type
            ) + self._grant_permissions_with_rejection_splitting(permission_grants[split_index:], permissions_field, assignment_type)

    def migrate_role_assignments(self, service_slug: str, service_type_name: str) -> None:
        """Import user and team assignments with a separate cursor for each.

        The RBAC cache is rebuilt once at the end in a finally block, not
        once per page — see ``_bulk_create_object_assignments_via_dab``.
        """
        self._log(f"Migrating role assignments from {service_slug} (type {service_type_name})", logging.INFO)
        roles_to_exclude = self._get_role_definitions_to_exclude(service_type_name)

        self.skip_counters = Counter()
        self._pending_role_rebuild_service_slug = service_slug
        self._object_roles_to_recompute = CursorStore.load_pending_role_ids(service_slug)
        total_created = 0
        try:
            for assignment_type in ('user', 'team'):
                list_assignments = self.client.list_user_assignments if assignment_type == 'user' else self.client.list_team_assignments
                cursor = CursorStore(service_slug, assignment_type, log_fn=self._log)
                created = self._paginate_and_create(list_assignments, assignment_type, roles_to_exclude, cursor)
                total_created += created
                self._log(f"  {assignment_type}: {created} assignments created", logging.INFO)
        finally:
            self._recompute_rbac_state(service_slug, total_created)

        total_skipped = sum(self.skip_counters.values())
        if total_skipped:
            skip_details = '\n'.join(f"  - {reason}: {count}" for reason, count in sorted(self.skip_counters.items()))
            self._log(f"Role assignment migration for {service_slug}: {total_skipped} assignments skipped:\n{skip_details}", logging.WARNING)

        self._log(f"Role assignment migration for {service_slug} completed ({total_created} total created)", logging.INFO)

    def _recompute_rbac_state(self, service_slug: str, total_created: int) -> None:
        """Run the deferred RBAC recomputation for one service's assignments.

        Assignment writes deferred their recomputation (recompute=False) so
        this runs once per service instead of once per page. Running in the
        caller's finally block attempts a rebuild even after a failed page
        fetch; a rebuild failure is logged separately because evaluations may
        remain stale.
        """
        object_role_ids = getattr(self, '_object_roles_to_recompute', None)
        if not object_role_ids:
            return
        try:
            CursorStore.record_pending_role_ids(service_slug, object_role_ids)
            self._log(
                f"Rebuilding RBAC cache ({total_created} assignments created, {len(object_role_ids)} object roles)",
                logging.INFO,
            )
            compute_team_member_roles()
            recompute_role_evaluations(ObjectRole.objects.filter(pk__in=object_role_ids))
            CursorStore.clear_pending_role_ids(service_slug)
        except Exception:  # noqa: BLE001 — fail the service while retaining pending rebuild work
            self._log(
                f"RBAC cache rebuild failed; role evaluations may remain stale until a subsequent RBAC recomputation succeeds.\n{traceback.format_exc()}",
                logging.ERROR,
            )
            raise RuntimeError(f"RBAC cache rebuild failed for {service_slug}; pending rebuild work was retained for retry") from None
