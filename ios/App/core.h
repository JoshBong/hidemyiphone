#pragma once

/// Runs one JSON request (see core/src/lib.rs) and returns the JSON reply. Blocks, so never call it on the main thread.
char *hmi_run(const char *json);
void hmi_free(char *reply);
