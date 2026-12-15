// SPDX-License-Identifier: AGPL-3.0-or-later
package io.github.raonitimo.jvmvpa.demo.load;

import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

/** Thin HTTP layer over {@link LoadService}; every endpoint returns the resulting {@link LoadStatus}. */
@RestController
@RequestMapping("/load")
public class LoadController {

    private final LoadService service;

    public LoadController(LoadService service) {
        this.service = service;
    }

    @PostMapping("/retain")
    public LoadStatus retain(@RequestParam long mb, @RequestParam(defaultValue = "1") int objectKb) {
        return service.retain(mb, objectKb);
    }

    @PostMapping("/churn")
    public LoadStatus churn(@RequestParam long mbPerSec, @RequestParam(defaultValue = "30") long seconds) {
        return service.churn(mbPerSec, seconds);
    }

    @PostMapping("/release")
    public LoadStatus release() {
        return service.release();
    }

    @PostMapping("/leak")
    public LoadStatus leak(@RequestParam long mbPerMin) {
        return service.startLeak(mbPerMin);
    }

    @PostMapping("/leak/stop")
    public LoadStatus leakStop() {
        return service.stopLeak();
    }

    @PostMapping("/native")
    public LoadStatus allocateNative(@RequestParam long mb) {
        return service.allocateNative(mb);
    }

    @PostMapping("/cpu")
    public LoadStatus cpu(@RequestParam(defaultValue = "1") int cores, @RequestParam(defaultValue = "30") long seconds) {
        return service.burnCpu(cores, seconds);
    }

    @GetMapping("/status")
    public LoadStatus status() {
        return service.status();
    }
}
