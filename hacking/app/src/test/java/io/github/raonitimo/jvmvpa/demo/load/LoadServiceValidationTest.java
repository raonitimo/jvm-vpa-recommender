// SPDX-License-Identifier: AGPL-3.0-or-later
package io.github.raonitimo.jvmvpa.demo.load;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

class LoadServiceValidationTest {

    private LoadService service;

    @BeforeEach
    void setUp() {
        // retain cap 10 MiB, native cap 10 MiB, churn 50 MiB/s, 5 s, leak 100 MiB/min, 2 cores, objects <= 64 KiB
        service = new LoadService(new LoadProperties(10, 10, 50, 5, 100, 2, 64, 20));
    }

    @AfterEach
    void tearDown() {
        service.shutdown();
    }

    @Test
    void retainRejectsNonPositiveMb() {
        assertThatThrownBy(() -> service.retain(0, 1)).isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> service.retain(-3, 1)).isInstanceOf(IllegalArgumentException.class);
    }

    @Test
    void retainRejectsBadObjectSize() {
        assertThatThrownBy(() -> service.retain(1, 0)).isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> service.retain(1, 65)).isInstanceOf(IllegalArgumentException.class);
    }

    @Test
    void retainRejectsRequestsAboveTheCap() {
        assertThatThrownBy(() -> service.retain(11, 1))
                .isInstanceOf(IllegalArgumentException.class)
                .hasMessageContaining("10");
        assertThat(service.status().retainedBytes()).isZero();
    }

    @Test
    void retainCapIsCumulative() {
        service.retain(6, 1);
        assertThatThrownBy(() -> service.retain(5, 1)).isInstanceOf(IllegalArgumentException.class);
        assertThat(service.status().retainedBytes()).isEqualTo(6L * LoadService.MB);
    }

    @Test
    void churnRejectsBadParameters() {
        assertThatThrownBy(() -> service.churn(0, 1)).isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> service.churn(1, 0)).isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> service.churn(51, 1)).isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> service.churn(1, 6)).isInstanceOf(IllegalArgumentException.class);
    }

    @Test
    void leakRejectsBadParameters() {
        assertThatThrownBy(() -> service.startLeak(0)).isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> service.startLeak(101)).isInstanceOf(IllegalArgumentException.class);
    }

    @Test
    void nativeRejectsBadParameters() {
        assertThatThrownBy(() -> service.allocateNative(0)).isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> service.allocateNative(11)).isInstanceOf(IllegalArgumentException.class);
    }

    @Test
    void cpuRejectsBadParameters() {
        assertThatThrownBy(() -> service.burnCpu(0, 1)).isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> service.burnCpu(3, 1)).isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> service.burnCpu(1, 0)).isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> service.burnCpu(1, 6)).isInstanceOf(IllegalArgumentException.class);
    }
}
