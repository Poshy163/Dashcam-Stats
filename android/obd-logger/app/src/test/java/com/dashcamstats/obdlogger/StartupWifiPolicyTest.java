package com.dashcamstats.obdlogger;

import com.dashcamstats.obdlogger.WifiStartupGuard.ReconnectStage;
import org.junit.Test;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

public class StartupWifiPolicyTest {
    @Test public void oneLeaseProbeAndOneDeadlinePerWake() {
        StartupWifiPolicy policy = new StartupWifiPolicy();
        policy.observe(false, 0);
        policy.observe(true, 1_000);
        assertFalse(policy.takeLeasePlan(70_999));
        assertTrue(policy.takeLeasePlan(71_000));
        assertFalse(policy.takeLeasePlan(71_250));
        policy.acceptLeasePlan(1_000, 72_000, 107_500);
        assertFalse(policy.takeLateRetry(107_499));
        assertTrue(policy.takeLateRetry(107_500));
        policy.acceptLeasePlan(1_000, 73_000, 110_000);
        assertFalse(policy.takeLateRetry(110_000));
    }

    @Test public void stalledChecksFollowTheWakeEvenWhenIapPreventedPlanning() {
        StartupWifiPolicy policy = new StartupWifiPolicy();
        policy.observe(false, 0);
        long wake = 18_345;
        policy.observe(true, wake);
        StringBuilder probes = new StringBuilder();
        for (long age = 250; age <= 250_000; age += 250) {
            long now = wake + age;
            policy.observe(true, now);
            if (policy.takeReconnectWake(now) >= 0) probes.append(" early@").append(age);
            if (policy.takeLeasePlan(now)) probes.append(" plan@").append(age);
            // Reproduce 1 January. The planner saw iAP progress and returned no deadline.
            assertFalse(policy.takeLateRetry(now));
            if (policy.takeStalledCheck(now)) probes.append(" stalled@").append(age);
        }
        assertEquals(" early@35000 plan@70000 stalled@92000 stalled@150000 stalled@210000",
                probes.toString());
        assertEquals(235_000, StartupWifiPolicy.RECONNECT_WINDOW_MILLIS);
    }

    @Test public void fiveSecondToleranceNeverReplaysMissedSlotsOrConsumesTheWaitingDeadline() {
        StartupWifiPolicy policy = new StartupWifiPolicy();
        policy.observe(false, 0);
        policy.observe(true, 1_000);
        assertTrue(policy.takeLeasePlan(71_000));
        assertTrue(policy.acceptLeasePlan(1_000, 72_000, 108_500));
        assertFalse(policy.takeStalledCheck(92_999));
        assertTrue(policy.takeStalledCheck(98_000));
        assertFalse(policy.takeStalledCheck(98_000));
        assertTrue(policy.takeLateRetry(108_500));
        assertFalse(policy.takeStalledCheck(156_001));
        assertFalse(policy.takeStalledCheck(210_999));
        assertTrue(policy.takeStalledCheck(211_000));
        assertFalse(policy.takeStalledCheck(211_250));
    }

    @Test public void stalledChecksRequireContinuousIgnitionAndResetOnlyOnANewEdge() {
        StartupWifiPolicy policy = new StartupWifiPolicy();
        policy.observe(true, 0);
        assertFalse(policy.takeStalledCheck(92_000));
        policy.observe(false, 100_000);
        policy.observe(true, 101_000);
        policy.observe(true, 106_001); // missed polls
        assertFalse(policy.takeStalledCheck(193_000));
        policy.observe(false, 200_000);
        policy.observe(true, 201_000);
        policy.observe(null, 202_000);
        policy.observe(true, 203_000);
        assertFalse(policy.takeStalledCheck(293_000));
        policy.observe(false, 300_000);
        policy.observe(true, 301_000);
        assertTrue(policy.takeStalledCheck(393_000));
        policy.observe(false, 394_000);
        assertFalse(policy.takeStalledCheck(451_000));
        policy.observe(true, 500_000);
        assertTrue(policy.takeStalledCheck(592_000));
    }

    @Test public void stalledAndWaitingProbesShareTheTokenAndOriginalPhoneEvents() {
        assertEquals("stalled", ReconnectStage.STALLED.mode);
        assertEquals("waiting", ReconnectStage.LATE.mode);
        for (ReconnectStage stage : new ReconnectStage[]{ReconnectStage.STALLED, ReconnectStage.LATE}) {
            assertTrue(stage.needsTokenArgument());
            assertEquals("zlink_phone_waiting_connect_requested", stage.phoneEvent("waiting_connect_requested"));
            assertEquals("zlink_phone_waiting_cycle_requested", stage.phoneEvent("waiting_cycle_requested"));
            assertEquals("requested", stage.reason("waiting_cycle_requested"));
            assertNull(stage.phoneEvent("reconnect_requested"));
        }
        assertEquals("zlink_phone_reconnect_requested", ReconnectStage.EARLY.phoneEvent("reconnect_requested"));
        assertNull(ReconnectStage.PLAN.phoneEvent("waiting_connect_requested"));
        assertFalse(ReconnectStage.PLAN.needsTokenArgument());
        assertFalse(ReconnectStage.EARLY.needsTokenArgument());
    }

    @Test public void reconnectEventsNeverEchoUnexpectedShellOutput() {
        for (String reason : new String[]{"stalled", "activity", "peer_busy", "recent", "identity",
                "handshake", "progress", "lease", "projection", "backup", "foreground"}) {
            assertEquals(reason, ReconnectStage.STALLED.reason("skip_" + reason));
        }
        for (ReconnectStage stage : ReconnectStage.values()) {
            for (String reply : new String[]{"", "skip_", "skip_phone 02:00:00:00:00:01",
                    "waiting_cycle_requested\nextra", "late_due 1798801200", "skip_unknown_detail"}) {
                assertEquals("unknown", stage.reason(reply));
                assertNull(stage.phoneEvent(reply));
            }
        }
    }

    @Test public void ignoresOldPlannersAndAbandonedDeadlines() {
        StartupWifiPolicy policy = new StartupWifiPolicy();
        policy.observe(false, 0);
        policy.observe(true, 1_000);
        assertTrue(policy.takeLeasePlan(71_000));
        policy.observe(null, 72_000);
        policy.observe(true, 74_000);
        assertEquals(-1, policy.currentWake());
        policy.observe(false, 80_000);
        policy.observe(true, 81_000);
        assertTrue(policy.takeLeasePlan(151_000));
        policy.acceptLeasePlan(1_000, 151_000, 172_000);
        assertFalse(policy.takeLateRetry(172_000));
        policy.acceptLeasePlan(81_000, 152_000, 171_000);
        assertFalse(policy.takeLateRetry(177_000));
        assertFalse(policy.takeLateRetry(178_000));
    }

    @Test public void rejectsPlansOutsideStartupAndLateRepliesAfterSuspend() {
        StartupWifiPolicy policy = new StartupWifiPolicy();
        policy.observe(false, 0);
        policy.observe(true, 1_000);
        assertFalse(policy.takeLeasePlan(80_000));
        policy.observe(false, 100_000);
        policy.observe(true, 101_000);
        assertTrue(policy.takeLeasePlan(171_000));
        policy.acceptLeasePlan(101_000, 172_000, 160_000);
        assertFalse(policy.takeLateRetry(172_000));
        policy.acceptLeasePlan(101_000, 172_000, 301_001);
        policy.acceptLeasePlan(101_000, 201_001, 250_000);
        assertFalse(policy.takeLateRetry(250_000));
        policy.acceptLeasePlan(101_000, 172_000, 301_000);
        assertFalse(policy.takeLateRetry(301_001));
    }

    @Test public void reconnectCheckFiresOnceAfterTheNormalStartupWindow() {
        StartupWifiPolicy policy = new StartupWifiPolicy();
        policy.observe(false, 0);
        policy.observe(true, 1_000);
        for (long now = 5_000; now <= 35_000; now += 5_000) policy.observe(true, now);
        assertEquals(-1, policy.takeReconnectWake(35_999));
        assertEquals(0, policy.observe(true, 36_000));
        assertEquals(1_000, policy.takeReconnectWake(36_000));
        assertEquals(-1, policy.takeReconnectWake(36_001));
    }

    @Test public void missedOnObservationsDropPhonePlansButAnOffToOnWakeMayFollowSleep() {
        StartupWifiPolicy policy = new StartupWifiPolicy();
        policy.observe(false, 0);
        policy.observe(true, 500_000);
        assertEquals(500_000, policy.currentWake());
        policy.observe(true, 505_000);
        policy.observe(true, 510_001);
        assertEquals(-1, policy.currentWake());
        assertEquals(-1, policy.takeReconnectWake(535_000));
        assertFalse(policy.takeLeasePlan(570_000));
    }

    @Test public void reconnectCheckRequiresAnUninterruptedRecentIgnitionEdge() {
        StartupWifiPolicy policy = new StartupWifiPolicy();
        policy.observe(true, 0);
        assertEquals(-1, policy.takeReconnectWake(35_000));
        policy.observe(false, 40_000);
        policy.observe(true, 41_000);
        policy.observe(null, 42_000);
        assertEquals(-1, policy.takeReconnectWake(76_000));
        policy.observe(false, 80_000);
        policy.observe(true, 81_000);
        assertEquals(-1, policy.takeReconnectWake(125_000));
        policy.observe(false, 130_000);
        policy.observe(true, 131_000);
        policy.observe(false, 160_000);
        assertEquals(-1, policy.takeReconnectWake(166_000));
    }

    @Test public void wakeHoldsOnceForThirtySeconds() {
        StartupWifiPolicy policy = new StartupWifiPolicy();
        assertEquals(0, policy.observe(false, 100));
        assertEquals(31_000, policy.observe(true, 1_000));
        assertEquals(31_000, policy.observe(true, 30_999));
        assertEquals(0, policy.observe(true, 31_000));
        assertEquals(0, policy.observe(true, 90_000));
    }
    @Test public void offCancelsAndNextStartGetsFreshHold() {
        StartupWifiPolicy policy = new StartupWifiPolicy();
        policy.observe(false, 0);
        policy.observe(true, 1_000);
        assertEquals(0, policy.observe(false, 2_000));
        assertEquals(33_000, policy.observe(true, 3_000));
    }
    @Test public void attachingMidDriveDoesNotDisconnect() {
        StartupWifiPolicy policy = new StartupWifiPolicy();
        assertEquals(0, policy.observe(true, 1_000));
        assertEquals(0, policy.observe(true, 2_000));
    }
    @Test public void unknownReleasesAndCannotInventIgnitionEdge() {
        StartupWifiPolicy policy = new StartupWifiPolicy();
        policy.observe(false, 0);
        policy.observe(true, 1_000);
        assertEquals(0, policy.observe(null, 2_000));
        assertEquals(0, policy.observe(true, 3_000));
        policy.observe(false, 4_000);
        assertEquals(35_000, policy.observe(true, 5_000));
    }
    @Test public void timeSpentSuspendedDoesNotExtendExistingHold() {
        StartupWifiPolicy policy = new StartupWifiPolicy();
        policy.observe(false, 0);
        policy.observe(true, 1_000);
        assertEquals(0, policy.observe(true, 600_000));
    }
}
