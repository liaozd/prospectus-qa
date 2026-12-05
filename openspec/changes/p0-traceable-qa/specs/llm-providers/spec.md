# Spec Delta

## Purpose

让模型后端可配置、可替换、可计量，使开发期的托管模型与目标机的本地模型用同一套代码接入。

## ADDED Requirements

### Requirement: 以 profile 配置模型接入
对话模型与向量模型的接入 SHALL 通过具名 profile 配置（服务地址、凭据引用、模型名）；切换 profile 不需要改代码。

#### Scenario: 从托管切换到本地
- **WHEN** 用户把生效的 profile 从托管服务改为本地服务
- **THEN** 同一条问答命令改为调用本地模型，其余代码不变

### Requirement: 统一使用 OpenAI 兼容协议
所有对话与向量化调用 MUST 使用 OpenAI 兼容的接口协议。

#### Scenario: 接入新的兼容服务
- **WHEN** 新后端提供了 OpenAI 兼容的服务地址与模型名
- **THEN** 新增一个 profile 后即可使用，无需适配代码

### Requirement: 凭据不进入版本库
凭据 MUST 通过环境变量或未纳入版本库的密钥文件提供；配置文件中只出现凭据的引用名。

#### Scenario: 检查配置文件
- **WHEN** 查看纳入版本库的配置文件
- **THEN** 其中只有凭据引用名，没有任何密钥明文

### Requirement: 本地 profile 离线运行
本地 profile SHALL 在目标机（单张 16GB 显存的 GPU）上运行对话模型与向量模型，模型加载完成后运行时不依赖外部网络；向量模型可以运行在 CPU 上。

#### Scenario: 断网后问答
- **WHEN** 模型已加载后断开外网，再运行问答
- **THEN** 问答正常完成

### Requirement: 托管模型的开放性
用于上报结果的托管 profile SHALL 使用权重公开、可自行部署的模型；任何例外 MUST 在 README 中说明。

#### Scenario: 记录模型开放性
- **WHEN** 查看 README 中的模型表
- **THEN** 每个 profile 的模型都标明是否可自行部署

### Requirement: 按题聚合用量
模型接入层 MUST 按题聚合每次调用的输入与输出 token 数与调用次数，并汇总到该题的输出。

#### Scenario: 多角色调用
- **WHEN** 一道题先后经过文档专员、作答与校验三次模型调用
- **THEN** 输出的 tokens 为三者的总和

### Requirement: 确定性解码默认开启
调用默认 MUST 使用 temperature 0，并在后端支持时传入固定随机种子；agent 循环中的调用默认关闭思考模式。

#### Scenario: 后端不支持种子
- **WHEN** 后端不接受随机种子参数
- **THEN** 该参数被忽略，调用正常完成

### Requirement: 角色级模型覆盖
系统 SHALL 支持为不同角色（如路由与作答）指定不同的模型。

#### Scenario: 路由使用小模型
- **WHEN** 配置中为路由角色指定了更小的模型
- **THEN** 路由调用使用该模型，其他角色不受影响

### Requirement: 调用失败处理
对超时与服务端错误，接入层 MUST 进行有上限的重试；重试仍失败时把错误限定在当前题目内。

#### Scenario: 瞬时错误后成功
- **WHEN** 某次调用先后返回两次服务端错误，第三次成功
- **THEN** 调用成功，题目正常完成

#### Scenario: 持续失败
- **WHEN** 某题的调用重试后仍失败
- **THEN** 该题输出说明原因的拒答，批次不中断
