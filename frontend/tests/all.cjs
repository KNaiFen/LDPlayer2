// Node 20 isolates each entry file. Register all suites together to share the TS loader.
require("./logic.test.cjs");
require("./async_api.test.cjs");
require("./gates.test.cjs");
