from __future__ import annotations

import unittest
from unittest.mock import patch

from ldplayer2_core.admission import Slots, UnifiedAdmission, allocate_slots
from ldplayer2_core.cpu_affinity import is_non_idle, parse_ldplayer_list2
from ldplayer2_core.events import LaunchDeferred


class UnifiedAdmissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.admission = UnifiedAdmission()
        self.business: set[str] = set()
        self.connections = {"a": object(), "b": object()}
        self.admission.bind(lambda: 16, lambda: self.business, lambda: self.connections)

    def sample(self, a=(), b=()) -> None:
        version = self.admission.begin_sample()
        for core, indexes in (("a", a), ("b", b)):
            self.admission.record_sample(core, self.connections[core], version, indexes)

    def test_host_memory_reserves_on_launch_and_blocks_net_new_relaunch_only_on_same_core(self):
        transitions = []
        settings = (3584, 1024, 1331)
        self.admission.bind(lambda: 16, lambda: self.business, lambda: self.connections,
                            memory_guard_config=lambda: settings,
                            on_memory_guard_transition=lambda core, paused, detail: transitions.append((core, paused)))
        self.sample()
        low = LaunchDeferred("host_memory_low")
        with patch("ldplayer2_core.admission.monotonic", return_value=0) as clock:
            self.admission.record_host_memory("a", self.connections["a"], {"phys_avail_mib": 6000}, sample_seq=1)
            self.assertIsNone(self.admission.reserve_regular("a:1"))
            self.admission.release_regular("a:1", keep_memory_reserve=True)
            self.business.add("a:1")
            self.assertEqual(self.admission.reserve_regular("a:2"), low)
            self.assertEqual(self.admission.reserve_regular("a:1", continuing=True, relaunch=True), low)
            self.assertEqual(self.admission.regular_slots("a"), 0)
            self.assertGreater(self.admission.regular_slots("b"), 0)
            self.assertGreater(self.admission.regular_slots(), 0)
            self.assertIsNone(self.admission.reserve_regular("a:1", continuing=True, reboot=True))
            self.admission.release_regular("a:1")  # LaunchDeferred: this reboot did not create the reservation.
            self.assertEqual(self.admission.memory_pressure_cores()["a"]["pending_reserve_mib"], 1331)
            self.assertIsNone(self.admission.reserve_regular("a:3", allow_over_capacity=True))
            self.admission.release_regular("a:3")
            self.admission.set_intercept("a:4")
            # Maintenance claims now share the total T=D capacity and stay blocked by the memory guard.
            self.assertEqual(self.admission.claim_node_group("a"), ())

            clock.return_value = 30
            self.admission.record_host_memory("a", self.connections["a"], {"phys_avail_mib": 5500}, sample_seq=2)
            self.assertEqual(self.admission.snapshot()["memory_pressure_cores"]["a"], {
                "paused": True, "stale": False, "phys_avail_mib": 5500, "pending_reserve_mib": 665,
                "effective_avail_mib": 4835, "min_avail_mib": 3584, "resume_avail_mib": 4608,
                "per_vm_reserve_mib": 1331,
            })
            clock.return_value = 60
            self.assertIsNone(self.admission.memory_block("a"))
            self.assertEqual(self.admission.memory_pressure_cores()["a"]["pending_reserve_mib"], 0)
            self.assertEqual(transitions, [("a", True), ("a", False)])
            self.assertIsNone(self.admission.reserve_regular("a:1", continuing=True, relaunch=True))
            self.admission.release_regular("a:1", keep_memory_reserve=True)
            self.assertEqual(self.admission.memory_pressure_cores()["a"]["pending_reserve_mib"], 1331)
            settings = (3584, 1024, 0)
            self.assertEqual(self.admission.memory_pressure_cores()["a"]["pending_reserve_mib"], 0)
            self.admission.notify_regular_stopped("a:1")
            settings = (3584, 1024, 1331)
            self.assertEqual(self.admission.memory_pressure_cores()["a"]["pending_reserve_mib"], 0)

    def test_host_memory_hysteresis_and_duplicate_sequence_expire_per_connection(self):
        settings = (3584, 1024, 500)
        transitions = []
        self.admission.bind(lambda: 16, lambda: self.business, lambda: self.connections,
                            memory_guard_config=lambda: settings,
                            on_memory_guard_transition=lambda core, paused, detail: transitions.append((core, paused)))
        self.sample()
        conn = self.connections["a"]
        low = LaunchDeferred("host_memory_low")
        with patch("ldplayer2_core.admission.monotonic", return_value=0) as clock:
            self.admission.record_host_memory("a", conn, {"phys_avail_mib": 4000}, sample_seq=1)
            self.assertEqual(self.admission.memory_block("a"), low)
            self.admission.record_host_memory("a", conn, {"phys_avail_mib": 4607}, sample_seq=2)
            self.assertEqual(self.admission.memory_block("a"), low)
            self.admission.record_host_memory("a", conn, {"phys_avail_mib": 4608}, sample_seq=3)
            self.assertIsNone(self.admission.memory_block("a"))
            clock.return_value = 90
            self.admission.record_host_memory("a", conn, {"phys_avail_mib": 4608}, sample_seq=3)
            self.assertIsNone(self.admission.memory_block("a"))
            clock.return_value = 90.1
            self.assertEqual(self.admission.memory_block("a"), low)
            self.assertTrue(self.admission.memory_pressure_cores()["a"]["stale"])
            self.admission.record_host_memory("a", conn, {"phys_avail_mib": 9000}, sample_seq=2)
            self.assertEqual(self.admission.memory_block("a"), low)
            self.assertEqual(transitions, [("a", True), ("a", False), ("a", True)])
            self.connections["a"] = object()
            self.assertEqual(self.admission.memory_pressure_cores(), {})
            self.admission.record_host_memory("a", conn, {"phys_avail_mib": 4000}, sample_seq=4)
            self.assertIsNone(self.admission.memory_block("a"))
            self.admission.record_host_memory("a", self.connections["a"], {"phys_avail_mib": 4200}, sample_seq=1)
            self.assertIsNone(self.admission.memory_block("a"))
            settings = (0, 1024, 500)
            clock.return_value = 200
            self.assertIsNone(self.admission.memory_block("a"))
            detail = self.admission.memory_pressure_cores()["a"]
            self.assertFalse(detail["paused"])
            self.assertFalse(detail["stale"])

    def test_full_capacity_table(self) -> None:
        for business, maintenance, expected in (
            (16, 0, Slots(0, 0)), (16, 1, Slots(0, 0)),
            (15, 0, Slots(1, 0)), (15, 1, Slots(0, 0)),
            (12, 0, Slots(4, 0)), (11, 0, Slots(4, 1)),
            (12, 4, Slots(0, 0)), (14, 1, Slots(1, 0)),
        ):
            with self.subTest(business=business, maintenance=maintenance):
                self.assertEqual(allocate_slots(16, 4, business, maintenance, 8, sample_trusted=True), expected)
        self.assertEqual(allocate_slots(16, 4, 11, 0, 8, sample_trusted=True, launch_gate_allows_regular=False), Slots(4, 0))
        for lower_bound in (0, 11, 16):
            self.assertEqual(allocate_slots(16, 4, lower_bound, 0, 8, sample_trusted=False), Slots(0, 0))
        self.assertEqual(allocate_slots(16, 4, 10, 0, 8, sample_trusted=True, host_exclusive=True), Slots(0, 0))

    def test_strict_list2_rejects_empty_or_corrupted_output(self) -> None:
        for output in ("", "\r\n  ", "1,\ufffd,0,0,0,-1,-1"):
            with self.subTest(output=output), self.assertRaisesRegex(ValueError, "empty LDPlayer list2 output"):
                parse_ldplayer_list2(output, strict=True)

    def test_physical_records_and_disconnection_preserve_union_and_claims(self) -> None:
        output = (
            "1,inactive,0,0,0,-1,-1\n"
            "2,title,with commas,0,0,2,-1,-1,720,1280,240\n"
            "3,android,0,0,1,-1,-1\n"
            "4,dnplayer,0,0,0,111,-1\n"
            "99,external vbox,0,0,0,-1,222\n"
        )
        records = parse_ldplayer_list2(output, strict=True)
        non_idle = [key for key, record in records.items() if is_non_idle(record)]
        self.assertEqual(non_idle, [2, 3, 4, 99])
        with self.assertRaises(ValueError):
            parse_ldplayer_list2(output + "100,partial\n", strict=True)
        self.business.update({"a:3", "a:5", "b:3"})
        self.sample(non_idle)
        self.assertEqual(self.admission.compute_occupancy().regular, {"a:2", "a:3", "a:4", "a:5", "a:99", "b:3"})
        self.admission.set_intercept("a:1")
        self.assertEqual(self.admission.claim_node_online(), "a:1")
        self.assertFalse(self.admission.release_node_online("a:1"))  # pre-claim sample
        self.assertIsNone(self.admission.reserve_regular("a:6"))
        self.admission.release_regular("a:6", uncertain=True)
        old_connection = self.connections["a"]
        self.connections["a"] = None
        unknown = self.admission.compute_occupancy()
        self.assertFalse(unknown.sample_trusted)
        self.assertIn("a:6", unknown.regular)
        self.assertEqual(unknown.maintenance, {"a:1"})
        self.assertEqual(self.admission.reserve_regular("b:7"), LaunchDeferred("sample_untrusted"))
        self.assertFalse(self.admission.release_node_online("a:1"))
        self.connections["a"] = object()
        stale = self.admission.begin_sample()
        self.admission.record_sample("a", old_connection, stale, [])
        self.assertFalse(self.admission.compute_occupancy().sample_trusted)
        self.sample([1])
        self.assertNotIn("a:1", self.admission.compute_occupancy().regular)
        self.assertFalse(self.admission.release_node_online("a:1"))
        self.admission.mark_maintenance_exit("a:1")
        self.sample()
        self.assertTrue(self.admission.release_node_online("a:1"))
        self.assertNotIn("a:6", self.admission.compute_occupancy().regular)

    def test_fifo_skips_busy_head_reserves_maintenance_first_and_honors_target_gate(self) -> None:
        self.business.update(f"a:{i}" for i in range(1, 11))
        self.sample([11])
        for key in ("a:1", "a:11", "a:12", "a:13", "b:12", "b:13"):
            self.admission.set_intercept(key)
        self.admission.set_launch_gate("b", allows_regular=False)
        self.assertEqual(self.admission.regular_slots("b"), 0)
        self.assertEqual(self.admission.reserve_regular("b:99"), LaunchDeferred())
        self.assertIsNone(self.admission.reserve_regular("a:99"))
        self.assertEqual([self.admission.claim_node_online() for _ in range(5)], ["a:12", "a:13", "b:12", "b:13", None])
        self.assertEqual(self.admission.reserve_regular("a:1", continuing=True), LaunchDeferred("maintenance"))
        self.admission.set_intercept("a:1", False)
        self.admission.set_launch_gate("b", allows_regular=True)
        self.assertEqual(self.admission.regular_slots("b"), 0)
        self.assertTrue(self.admission.register_host_exclusive("a"))
        self.assertFalse(self.admission.register_host_exclusive("a"))
        self.assertFalse(self.admission.host_exclusive_ready("a"))
        self.assertEqual(self.admission.reserve_regular("a:98"), LaunchDeferred("maintenance"))
        self.admission.release_host_exclusive("a")
        self.assertIsNone(self.admission.launch_block("a:1"))

    def test_full_slot_borrow_cannot_repeat_or_backfill(self) -> None:
        self.business.update(f"a:{index}" for index in range(16))
        self.sample()
        self.admission.set_intercept("a:16")
        self.admission.set_intercept("a:17")
        # Option A keeps T=D strict; a full daily pool cannot borrow a maintenance slot.
        self.assertIsNone(self.admission.claim_node_online())
        self.assertIsNone(self.admission.claim_node_online())
        self.business.remove("a:15")
        self.assertEqual(self.admission.claim_node_online(), "a:16")
        self.assertEqual(self.admission.reserve_regular("a:15"), LaunchDeferred("capacity"))
        self.admission.record_sample("a", self.connections["a"], self.admission.begin_sample(), None)
        self.assertFalse(self.admission.compute_occupancy().sample_trusted)
        self.assertIsNone(self.admission.claim_node_online())
        self.assertEqual(self.admission.regular_slots(), 0)

    def test_older_inflight_sample_cannot_overwrite_newer_failure(self) -> None:
        old = self.admission.begin_sample()
        self.sample([1])
        new = self.admission.begin_sample()
        self.admission.record_sample("a", self.connections["a"], new, None)
        self.admission.record_sample("a", self.connections["a"], old, [])
        occupancy = self.admission.compute_occupancy()
        self.assertEqual(occupancy.regular, {"a:1"})
        self.assertFalse(occupancy.sample_trusted)

    def test_claim_node_group_supports_up_to_twelve_when_configured(self) -> None:
        self.sample()
        keys = [f"a:{i}" for i in range(1, 15)]
        for key in keys:
            self.admission.set_intercept(key, concurrency=12)
        claimed = self.admission.claim_node_group("a", keys=keys, concurrency=12)
        self.assertEqual(claimed, tuple(f"a:{i}" for i in range(1, 13)))

    def test_manual_over_capacity_bypass_still_respects_guards_and_keeps_scheduler_capped(self) -> None:
        self.business.update(f"a:{i}" for i in range(1, 17))
        self.sample()
        # Automated launch is blocked by capacity
        self.assertEqual(self.admission.reserve_regular("a:17"), LaunchDeferred("capacity"))
        # Manual launch is allowed over capacity and counted into occupancy
        self.assertIsNone(self.admission.reserve_regular("a:17", allow_over_capacity=True))
        self.assertEqual(self.admission.snapshot()["regular_occupied"], 17)
        self.assertEqual(self.admission.regular_slots(), 0)
        # Same node cannot double-launch while busy
        self.assertEqual(self.admission.reserve_regular("a:17", allow_over_capacity=True), LaunchDeferred("node_busy"))
        self.admission.release_regular("a:17")
        # Maintenance / drain / target launch gate still block manual over-capacity launch
        self.admission.set_intercept("a:18")
        self.assertEqual(self.admission.reserve_regular("a:18", allow_over_capacity=True), LaunchDeferred("maintenance"))
        self.admission.set_intercept("a:18", False)
        self.admission.set_drain(True)
        self.assertEqual(self.admission.reserve_regular("a:18", allow_over_capacity=True), LaunchDeferred("drain"))
        self.admission.set_drain(False)
        self.admission.set_launch_gate("a", allows_regular=False)
        self.assertEqual(self.admission.reserve_regular("a:18", allow_over_capacity=True), LaunchDeferred("launch_gate_busy"))
        self.admission.set_launch_gate("a", allows_regular=True)
        # Another unrelated offline core does not block manual launch on an online core with trusted sample
        self.connections["b"] = None
        self.assertEqual(self.admission.reserve_regular("a:18"), LaunchDeferred("sample_untrusted"))
        self.assertIsNone(self.admission.reserve_regular("a:18", allow_over_capacity=True))
        self.admission.release_regular("a:18")
