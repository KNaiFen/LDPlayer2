// Node 20 isolates each entry file. Register all suites together to share the TS loader.
require("./logic.test.cjs");
require("./async_api.test.cjs");
require("./gates.test.cjs");
require("./frontend_regressions.test.cjs");
require("./proxy.test.cjs");
require("./proxy_phase2.test.cjs");
require("./proxy_phase3.test.cjs");
require("./proxy_phase4.test.cjs");
require("./ops_health.test.cjs");
require("./ops_queue.test.cjs");
require("./ops_optimizer_and_settings.test.cjs");
require("./ops_artifacts_and_distribute.test.cjs");
require("./ops_disks.test.cjs");
require("./config_guard.test.cjs");
require("./card_preview_scheduler.test.cjs");
require("./modal_stack_scrollbar.test.cjs");
require("./node_operations.test.cjs");
