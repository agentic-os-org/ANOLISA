# SWE-bench Runner Agent 注册表

[English](agent-registry.md)

`list_available_agent_names()`、`is_known_agent()` 和 `format_unknown_agent_error()` 共用同一套
可运行 Agent 集合：即 `get_agent()` 能解析出适配器的所有名称（已注册适配器类、延迟加载的
`_AGENT_MODULES` / `_ADAPTER_MODULES` 条目，以及声明了适配器类或模块的描述符）。仅描述符注册不在其中。

能力查询（`get_agent_descriptor()`、`agent_supports_run_option()`、`iter_required_binaries()`、
`iter_environment_checks()`）仍会读取仅描述符注册。延迟加载模块路径视为可信：路径损坏时在导入
阶段失败，模块未注册适配器时抛出明确错误。
