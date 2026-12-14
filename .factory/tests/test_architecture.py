import sys
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.capabilities import (
    CapabilityProfile,
    UnsupportedCapabilityError,
    capability_registry_from_profiles,
    load_capability_registry,
    resolve_product_capability,
)
from factory_core.product_targets import ProductTarget, resolve_product_targets
from factory_core.roles import (
    ROLE_SCOPE_SHARED,
    ROLE_SCOPE_TEAM,
    RoleResolutionError,
    load_role_registry,
    resolve_role,
)
from factory_core.worker_instance import (
    WorkerInstanceError,
    create_worker_instance,
    resolve_instance_role,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = FACTORY_ROOT / "config.yaml"
ROLES_PATH = FACTORY_ROOT / "roles.yaml"


class TestCapabilityResolution(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_capability_registry(CONFIG_PATH)

    def test_mobile_flutter_resolves(self) -> None:
        profile = resolve_product_capability(self.registry, "mobile", "flutter")
        self.assertEqual(profile.domain, "mobile")
        self.assertEqual(profile.technology, "flutter")
        self.assertEqual(profile.team_id, "mobile")
        self.assertTrue(profile.enabled)

    def test_mobile_flutter_case_insensitive(self) -> None:
        profile = resolve_product_capability(self.registry, " Mobile ", " Flutter ")
        self.assertEqual(profile.technology, "flutter")

    def test_unsupported_domain_rejected(self) -> None:
        with self.assertRaises(UnsupportedCapabilityError) as ctx:
            resolve_product_capability(self.registry, "web", "nextjs")
        self.assertIn("web", str(ctx.exception))
        self.assertIn("nextjs", str(ctx.exception))

    def test_supported_domain_unsupported_technology_rejected(self) -> None:
        with self.assertRaises(UnsupportedCapabilityError):
            resolve_product_capability(self.registry, "mobile", "react_native")

    def test_no_silent_flutter_fallback(self) -> None:
        with self.assertRaises(UnsupportedCapabilityError):
            resolve_product_capability(self.registry, "backend", "dotnet")

    def test_data_driven_registry_lookup_not_mobile_branching(self) -> None:
        registry = capability_registry_from_profiles(
            (
                CapabilityProfile(
                    domain="web",
                    technology="nextjs",
                    team_id="web",
                    enabled=True,
                    profile_id="web-nextjs",
                ),
                CapabilityProfile(
                    domain="mobile",
                    technology="flutter",
                    team_id="mobile",
                    enabled=True,
                ),
            )
        )
        web = resolve_product_capability(registry, "web", "nextjs")
        mobile = resolve_product_capability(registry, "mobile", "flutter")
        self.assertEqual(web.team_id, "web")
        self.assertEqual(mobile.team_id, "mobile")

    def test_disabled_profile_rejected(self) -> None:
        registry = capability_registry_from_profiles(
            (
                CapabilityProfile(
                    domain="mobile",
                    technology="flutter",
                    team_id="mobile",
                    enabled=False,
                ),
            )
        )
        with self.assertRaises(UnsupportedCapabilityError) as ctx:
            resolve_product_capability(registry, "mobile", "flutter")
        self.assertIn("disabled", str(ctx.exception).lower())

    def test_multiple_product_targets(self) -> None:
        registry = capability_registry_from_profiles(
            (
                CapabilityProfile(
                    domain="mobile",
                    technology="flutter",
                    team_id="mobile",
                    enabled=True,
                ),
                CapabilityProfile(
                    domain="web",
                    technology="nextjs",
                    team_id="web",
                    enabled=True,
                ),
            )
        )
        profiles = resolve_product_targets(
            registry,
            (
                ProductTarget("mobile", "flutter"),
                ProductTarget("web", "nextjs"),
            ),
        )
        self.assertEqual(len(profiles), 2)
        self.assertEqual(profiles[0].team_id, "mobile")
        self.assertEqual(profiles[1].team_id, "web")


class TestStableRoles(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_role_registry(ROLES_PATH)

    def test_flutter_developer_resolves(self) -> None:
        role = resolve_role(self.registry, "flutter_developer")
        self.assertEqual(role.scope, ROLE_SCOPE_TEAM)
        self.assertEqual(role.team_id, "mobile")
        self.assertEqual(role.domain, "mobile")
        self.assertEqual(role.technology, "flutter")
        self.assertIn("implementation", role.capabilities)

    def test_unknown_role_rejected(self) -> None:
        with self.assertRaises(RoleResolutionError):
            resolve_role(self.registry, "unknown_role")

    def test_shared_role_has_no_team(self) -> None:
        designer = resolve_role(self.registry, "designer")
        self.assertEqual(designer.scope, ROLE_SCOPE_SHARED)
        self.assertIsNone(designer.team_id)
        self.assertIsNone(designer.domain)
        self.assertIsNone(designer.technology)

    def test_team_role_has_team_affiliation(self) -> None:
        dev = resolve_role(self.registry, "flutter_developer")
        self.assertEqual(dev.scope, ROLE_SCOPE_TEAM)
        self.assertEqual(dev.team_id, "mobile")


class TestWorkerInstances(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_role_registry(ROLES_PATH)

    def test_two_instances_same_role_different_identity(self) -> None:
        a = create_worker_instance(
            self.registry, "flutter_developer", instance_id="instance-A"
        )
        b = create_worker_instance(
            self.registry, "flutter_developer", instance_id="instance-B"
        )
        self.assertNotEqual(a, b)
        self.assertNotEqual(a.instance_id, b.instance_id)
        self.assertEqual(a.role_id, b.role_id)

    def test_instances_resolve_same_stable_role(self) -> None:
        a = create_worker_instance(
            self.registry, "flutter_developer", instance_id="instance-A"
        )
        b = create_worker_instance(
            self.registry, "flutter_developer", instance_id="instance-B"
        )
        role_a = resolve_instance_role(self.registry, a)
        role_b = resolve_instance_role(self.registry, b)
        self.assertEqual(role_a, role_b)
        self.assertIs(role_a, role_b)

    def test_instance_does_not_duplicate_role_metadata(self) -> None:
        instance = create_worker_instance(
            self.registry, "flutter_developer", instance_id="instance-A"
        )
        self.assertFalse(hasattr(instance, "capabilities"))
        self.assertFalse(hasattr(instance, "scope"))
        role = resolve_instance_role(self.registry, instance)
        self.assertIn("implementation", role.capabilities)

    def test_invalid_role_for_instance_rejected(self) -> None:
        with self.assertRaises(WorkerInstanceError):
            create_worker_instance(self.registry, "not_a_role", instance_id="x")


if __name__ == "__main__":
    unittest.main()
