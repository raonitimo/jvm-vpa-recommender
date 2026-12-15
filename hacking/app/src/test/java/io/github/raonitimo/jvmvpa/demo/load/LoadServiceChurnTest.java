// SPDX-License-Identifier: AGPL-3.0-or-later
package io.github.raonitimo.jvmvpa.demo.load;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.awaitility.Awaitility.await;

import java.time.Duration;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

class LoadServiceChurnTest {

    private static final long MB = LoadService.MB;
    private LoadService service;

    @BeforeEach
    void setUp() {
        service = new LoadService(LoadProperties.defaults());
    }

    @AfterEach
    void tearDown() {
        service.shutdown();
    }

    @Test
    void churnStartsInTheBackgroundAndReportsActive() {
        LoadStatus s = service.churn(10, 2);
        assertThat(s.churnActive()).isTrue();
    }

    @Test
    void churnAllocatesRoughlyTheRequestedAmountWithoutRetainingIt() {
        service.churn(40, 1);
        await().atMost(Duration.ofSeconds(10)).until(() -> !service.status().churnActive());
        LoadStatus s = service.status();
        assertThat(s.churnedBytesTotal()).isBetween(30 * MB, 60 * MB);
        assertThat(s.retainedBytes()).isZero();
        assertThat(s.retainedObjects()).isZero();
    }

    @Test
    void churnedGarbageIsCollectable() {
        service.churn(64, 1);
        await().atMost(Duration.ofSeconds(10)).until(() -> !service.status().churnActive());
        System.gc();
        Runtime rt = Runtime.getRuntime();
        assertThat(rt.totalMemory() - rt.freeMemory()).isLessThan(rt.maxMemory() / 2);
    }

    @Test
    void secondChurnWhileActiveIsRejected() {
        service.churn(1, 3);
        assertThatThrownBy(() -> service.churn(1, 1)).isInstanceOf(IllegalStateException.class);
    }

    @Test
    void shutdownStopsAnActiveChurn() {
        service.churn(1, 30);
        service.shutdown();
        await().atMost(Duration.ofSeconds(5)).until(() -> !service.status().churnActive());
    }
}
