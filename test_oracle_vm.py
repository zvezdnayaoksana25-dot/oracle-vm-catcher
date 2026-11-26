from copy import deepcopy
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock, patch

import oci
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import oracle_vm as vm


def service(status, code, message="", headers=None):
    return oci.exceptions.ServiceError(status, code, headers or {}, message)


class MemoryState:
    def __init__(self):
        self.state = {"phase": "idle"}
        self.history = []
        self.notify_and_disable = Mock()

    def read(self):
        return deepcopy(self.state)

    def write(self, state):
        self.state = deepcopy(state)
        self.history.append(self.state)
        return self.read()


class PassTests(TestCase):
    def setUp(self):
        self.state = MemoryState()
        self.cloud = Mock()
        self.cloud.root = "root"
        self.cloud.existing.return_value = None
        self.cloud.ready.return_value = True
        self.cloud.preflight.return_value = (["a", "b", "c"], ["a", "b", "c"], "image")
        self.cloud.details.side_effect = lambda ad, image: {"ad": ad, "image": image}
        self.launch = self.cloud.compute.launch_instance = Mock(__name__="launch_instance")
        self.now = self.enterContext(patch("oracle_vm.time.time", return_value=54_000))
        self.enterContext(patch("oracle_vm.time.sleep"))
        self.enterContext(patch("oracle_vm.log"))

    def tick(self):
        return vm.run_pass(self.state, self.state.read(), self.cloud)

    def test_three_domains_when_all_full(self):
        self.launch.side_effect = service(500, "InternalError", "Out of host capacity.")
        self.assertEqual(self.tick()["phase"], "idle")
        self.assertEqual([c.args[0]["ad"] for c in self.launch.call_args_list], ["a", "b", "c"])
        self.assertEqual(len({c.kwargs["opc_retry_token"] for c in self.launch.call_args_list}), 3)
        self.assertEqual([r["phase"] for r in self.state.history], ["pending", "idle"] * 3)

    def test_replay_uses_same_payload_token_and_domain(self):
        self.launch.side_effect = [service(503, "InternalError"), NS(data=NS(id="fake"))]
        self.assertEqual(self.tick()["phase"], "pending")
        self.assertEqual(self.launch.call_count, 1)
        self.tick()
        self.assertEqual(self.launch.call_count, 1)
        self.now.return_value += 1800
        self.assertEqual(self.tick()["phase"], "success")
        self.assertEqual(self.launch.call_args_list[0], self.launch.call_args_list[1])
        self.assertEqual([r["phase"] for r in self.state.history], ["pending", "pending", "accepted", "success"])

    def test_changed_payload_and_expired_token_never_launch(self):
        self.launch.side_effect = oci.exceptions.RequestException("test")
        self.tick()
        start = self.now.return_value
        self.now.return_value += 1800
        self.cloud.preflight.return_value = (["a", "b", "c"], ["a", "b", "c"], "new-image")
        with self.assertRaisesRegex(vm.Stop, "изменились"):
            self.tick()
        self.now.return_value = start + vm.WINDOW
        with self.assertRaisesRegex(vm.Stop, "истекло"):
            self.tick()
        self.assertEqual(self.launch.call_count, 1)

    def test_accepted_not_visible_or_still_provisioning_never_replays(self):
        self.launch.return_value = NS(data=NS(id="fake"))
        self.cloud.ready.return_value = False
        self.assertEqual(self.tick()["phase"], "accepted")
        self.assertEqual(self.tick()["phase"], "accepted")
        self.cloud.existing.return_value = NS(id="fake")
        self.cloud.ready.return_value = True
        self.assertEqual(self.tick()["phase"], "success")
        self.assertEqual(self.launch.call_count, 1)

    def test_reconcile_after_runner_crashes_before_persisting_acceptance(self):
        self.launch.side_effect = SystemExit
        with self.assertRaises(SystemExit):
            self.tick()
        self.assertEqual(self.state.read()["phase"], "pending")
        self.cloud.existing.return_value = NS(id="fake")
        self.assertEqual(self.tick()["phase"], "success")
        self.assertEqual(self.launch.call_count, 1)

    def test_rate_limit_honors_retry_after_without_rotating(self):
        self.launch.side_effect = service(429, "TooManyRequests", headers={"Retry-After": "4000"})
        result = self.tick()
        self.assertEqual(result["phase"], "idle")
        self.assertEqual(result["next"] - self.now.return_value, 4000)
        self.assertEqual(self.launch.call_count, 1)

    def test_permanent_error_persists_terminal_and_notifies(self):
        self.launch.side_effect = service(400, "LimitExceeded", "do not leak this raw message")
        with patch.dict(vm.os.environ, {"OCI_MODE": "launch-free-only", "OCI_CHECK_ONLY": "false"}), \
                patch("oracle_vm.State", return_value=self.state), patch("oracle_vm.Cloud", return_value=self.cloud):
            self.assertEqual(vm.main(), 1)
            self.assertEqual(vm.main(), 1)
        self.assertEqual(self.launch.call_count, 1)
        state = self.state.read()
        self.assertEqual(state["phase"], "error")
        self.assertIn("LimitExceeded", state["message"])
        self.assertNotIn("raw message", state["message"])
        self.state.notify_and_disable.assert_called_with(state)

    def test_read_only_does_not_load_state_or_call_launch(self):
        with patch.dict(vm.os.environ, {"OCI_CHECK_ONLY": "true", "OCI_STATE_ISSUE": ""}), \
                patch("oracle_vm.State") as store, patch("oracle_vm.Cloud", return_value=self.cloud):
            self.assertEqual(vm.main(), 0)
        self.launch.assert_not_called()
        store.assert_not_called()

    def test_state_must_be_saved_before_launch(self):
        with patch.object(self.state, "write", side_effect=vm.Stop("save failed")):
            with self.assertRaises(vm.Stop):
                self.tick()
        self.launch.assert_not_called()


class PreflightTests(TestCase):
    def test_official_sdk_methods_accept_all_provisioning_arguments(self):
        # Keep every generated SDK method real; replace only its HTTP transport.
        cloud = object.__new__(vm.Cloud)
        cloud.root, cloud.subnet, cloud.key = "root", "subnet", "public-key"
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        config = {
            "tenancy": "ocid1.tenancy.oc1..fake",
            "user": "ocid1.user.oc1..fake",
            "fingerprint": "00:" * 15 + "00",
            "region": vm.REGION,
            "key_content": key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode(),
        }

        def make_client(kind):
            client = kind(config, retry_strategy=vm.RETRY)
            client.base_client.call_api = Mock()
            return client

        cloud.identity = make_client(oci.identity.IdentityClient)
        cloud.compute = make_client(oci.core.ComputeClient)
        cloud.network = make_client(oci.core.VirtualNetworkClient)
        cloud.storage = make_client(oci.core.BlockstorageClient)
        cloud.limits = make_client(oci.limits.LimitsClient)
        ads = ["one", "two", "three"]
        cloud.identity.base_client.call_api.side_effect = [
            NS(data=[NS(region_name=vm.REGION, is_home_region=True)], headers={}),
            NS(data=[NS(name=x) for x in ads], headers={}),
            NS(data=[NS(id="child", lifecycle_state="ACTIVE")], headers={}),
        ]
        igw = "ocid1.internetgateway.mock"
        cloud.network.base_client.call_api.side_effect = [
            NS(data=NS(compartment_id="root", vcn_id="vcn", display_name=vm.SUBNET_NAME,
                       lifecycle_state="AVAILABLE", prohibit_public_ip_on_vnic=False,
                       availability_domain=None, route_table_id="route")),
            NS(data=NS(id="vcn", compartment_id="root", display_name=vm.VNC_NAME, lifecycle_state="AVAILABLE")),
            NS(data=NS(route_rules=[NS(destination="0.0.0.0/0", network_entity_id=igw)])),
            NS(data=NS(vcn_id="vcn", lifecycle_state="AVAILABLE", is_enabled=True)),
        ]

        def image(name, time_created, compartment_id=None):
            return NS(id=name, display_name=name, time_created=time_created,
                      lifecycle_state="AVAILABLE", compartment_id=compartment_id)

        target = "Canonical-Ubuntu-24.04-Minimal-aarch64-2026.11.11-0"
        cloud.compute.base_client.call_api.side_effect = [
            NS(data=[image(target, 3), image("Canonical-Ubuntu-24.04-Minimal-aarch64-2026.12.01-0", 5, "root"),
                     image("Canonical-Ubuntu-24.04-Minimal-2026.12.01-0", 6)], headers={"opc-next-page": "page2"}),
            NS(data=[image("Canonical-Ubuntu-24.04-Minimal-aarch64-2026.10.10-0", 2)], headers={}),
            NS(data=[], headers={}),
            NS(data=[], headers={}),
            NS(data=NS(id="fake")),
        ]
        cloud.storage.base_client.call_api.return_value = NS(data=[], headers={})
        cloud.limits.base_client.call_api.side_effect = [
            NS(data=[NS(name="standard-a1-core-regional-count")], headers={}),
            NS(data=NS(available=2)),
            *[NS(data=NS(available=available)) for available in [1, 6, 1, 6, 1, 6]],
        ]
        domains, allowed, image_id = cloud.preflight()
        self.assertEqual(domains, sorted(ads))
        self.assertEqual(allowed, domains)
        self.assertEqual(image_id, target)
        body = cloud.details(domains[0], target)
        self.assertEqual(body.compartment_id, "root")
        self.assertIsNone(body.fault_domain)
        self.assertTrue(body.create_vnic_details.assign_public_ip)
        self.assertEqual((body.shape_config.ocpus, body.shape_config.memory_in_gbs), (1, 6))
        self.assertEqual((body.source_details.boot_volume_size_in_gbs, body.source_details.boot_volume_vpus_per_gb), (50, 10))
        self.assertEqual(cloud.storage.base_client.call_api.call_count, 8)
        response = vm.oci_call(cloud.compute.launch_instance, body, launch=True, opc_retry_token="fake")
        self.assertEqual(response.data.id, "fake")
        args = cloud.compute.base_client.call_api.call_args
        self.assertEqual(args.kwargs["method"], "POST")
        self.assertEqual(args.kwargs["header_params"]["opc-retry-token"], "fake")

    def test_unused_boot_volumes_and_stopped_instances_still_count(self):
        cloud = object.__new__(vm.Cloud)
        cloud.root = "root"
        cloud.identity, cloud.compute, cloud.storage = Mock(), Mock(), Mock()
        cloud.identity.list_compartments.return_value = NS(data=[], headers={})
        cloud.compute.list_instances.return_value = NS(data=[
            NS(shape=vm.SHAPE, lifecycle_state="STOPPED", shape_config=NS(ocpus=2, memory_in_gbs=6)),
        ], headers={})
        cloud.storage.list_volumes.return_value = NS(data=[], headers={})
        cloud.storage.list_boot_volumes.return_value = NS(data=[], headers={})
        with self.assertRaises(vm.Stop):
            cloud.free_inventory(["one", "two", "three"])
        cloud.compute.list_instances.return_value = NS(data=[], headers={})
        cloud.storage.list_boot_volumes.return_value = NS(data=[NS(lifecycle_state="AVAILABLE", size_in_gbs=55)], headers={})
        with self.assertRaises(vm.Stop):
            cloud.free_inventory(["one", "two", "three"])
