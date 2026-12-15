// SPDX-License-Identifier: AGPL-3.0-or-later
package io.github.raonitimo.jvmvpa.demo.load;

import org.springframework.boot.context.properties.ConfigurationProperties;

/**
 * Upper bounds for the load endpoints. Requests above these are rejected with HTTP 400.
 *
 * @param leakTickMillis how often the leak task appends memory (tests use a small value)
 */
@ConfigurationProperties(prefix = "load")
public record LoadProperties(
        long maxRetainMb,
        long maxNativeMb,
        long maxChurnMbPerSec,
        long maxSeconds,
        long maxLeakMbPerMin,
        int maxCpuCores,
        int maxObjectKb,
        long leakTickMillis) {

    public LoadProperties {
        if (maxRetainMb <= 0) maxRetainMb = 4096;
        if (maxNativeMb <= 0) maxNativeMb = 4096;
        if (maxChurnMbPerSec <= 0) maxChurnMbPerSec = 2048;
        if (maxSeconds <= 0) maxSeconds = 3600;
        if (maxLeakMbPerMin <= 0) maxLeakMbPerMin = 6000;
        if (maxCpuCores <= 0) maxCpuCores = 8;
        if (maxObjectKb <= 0) maxObjectKb = 256;
        if (leakTickMillis <= 0) leakTickMillis = 100;
    }

    public static LoadProperties defaults() {
        return new LoadProperties(0, 0, 0, 0, 0, 0, 0, 0);
    }
}
