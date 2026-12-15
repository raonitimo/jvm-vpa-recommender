// SPDX-License-Identifier: AGPL-3.0-or-later
package io.github.raonitimo.jvmvpa.demo.load;

import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.autoconfigure.web.servlet.WebMvcTest;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.MockMvc;

@WebMvcTest(LoadController.class)
class LoadControllerTest {

    private static final LoadStatus STATUS = new LoadStatus(1024, 1, 0, false, 0, false, 0, false, 5, 10);

    @Autowired
    private MockMvc mvc;

    @MockitoBean
    private LoadService service;

    @Test
    void retainDelegatesWithDefaultObjectSizeOfOneKb() throws Exception {
        when(service.retain(anyLong(), anyInt())).thenReturn(STATUS);
        mvc.perform(post("/load/retain").param("mb", "64"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.retainedBytes").value(1024));
        verify(service).retain(64, 1);
    }

    @Test
    void retainPassesObjectKb() throws Exception {
        when(service.retain(anyLong(), anyInt())).thenReturn(STATUS);
        mvc.perform(post("/load/retain").param("mb", "8").param("objectKb", "4")).andExpect(status().isOk());
        verify(service).retain(8, 4);
    }

    @Test
    void missingRequiredParameterIsABadRequest() throws Exception {
        mvc.perform(post("/load/retain")).andExpect(status().isBadRequest());
    }

    @Test
    void nonNumericParameterIsABadRequest() throws Exception {
        mvc.perform(post("/load/retain").param("mb", "lots")).andExpect(status().isBadRequest());
    }

    @Test
    void invalidArgumentFromTheServiceIsABadRequestWithAMessage() throws Exception {
        when(service.retain(anyLong(), anyInt())).thenThrow(new IllegalArgumentException("too big"));
        mvc.perform(post("/load/retain").param("mb", "999999"))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.error").value("too big"));
    }

    @Test
    void conflictingStateIsReportedAs409() throws Exception {
        when(service.churn(anyLong(), anyLong())).thenThrow(new IllegalStateException("a churn is already running"));
        mvc.perform(post("/load/churn").param("mbPerSec", "10").param("seconds", "5"))
                .andExpect(status().isConflict())
                .andExpect(jsonPath("$.error").value("a churn is already running"));
    }

    @Test
    void churnDelegates() throws Exception {
        when(service.churn(anyLong(), anyLong())).thenReturn(STATUS);
        mvc.perform(post("/load/churn").param("mbPerSec", "10").param("seconds", "5")).andExpect(status().isOk());
        verify(service).churn(10, 5);
    }

    @Test
    void releaseDelegates() throws Exception {
        when(service.release()).thenReturn(STATUS);
        mvc.perform(post("/load/release")).andExpect(status().isOk());
        verify(service).release();
    }

    @Test
    void leakAndStopDelegate() throws Exception {
        when(service.startLeak(anyLong())).thenReturn(STATUS);
        when(service.stopLeak()).thenReturn(STATUS);
        mvc.perform(post("/load/leak").param("mbPerMin", "30")).andExpect(status().isOk());
        mvc.perform(post("/load/leak/stop")).andExpect(status().isOk());
        verify(service).startLeak(30);
        verify(service).stopLeak();
    }

    @Test
    void nativeDelegates() throws Exception {
        when(service.allocateNative(anyLong())).thenReturn(STATUS);
        mvc.perform(post("/load/native").param("mb", "100")).andExpect(status().isOk());
        verify(service).allocateNative(100);
    }

    @Test
    void cpuDelegatesWithDefaults() throws Exception {
        when(service.burnCpu(anyInt(), anyLong())).thenReturn(STATUS);
        mvc.perform(post("/load/cpu").param("cores", "2").param("seconds", "30")).andExpect(status().isOk());
        verify(service).burnCpu(2, 30);
    }

    @Test
    void statusIsAGet() throws Exception {
        when(service.status()).thenReturn(STATUS);
        mvc.perform(get("/load/status"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.heapMaxBytes").value(10));
        mvc.perform(post("/load/status")).andExpect(status().isMethodNotAllowed());
    }

    @Test
    void loadEndpointsRejectGet() throws Exception {
        mvc.perform(get("/load/release")).andExpect(status().isMethodNotAllowed());
    }
}
