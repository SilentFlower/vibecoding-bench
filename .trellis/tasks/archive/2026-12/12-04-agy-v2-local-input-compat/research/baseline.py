"""用合成 Gemini Part 对照发布内核的输入结果。@return 打印结构化结果。"""
from agy_runtime.contract import InputError
from agy_runtime.tui_caller_tools import tool_definitions
from agy_runtime.tui_history import client_history

def tool_call(name="lookup", ident="one", **args):
    """构造无副作用的历史调用。@param name 名称。@param ident 合成编号。@param args 输入。@return Part。"""
    return {"functionCall": {"name": name, "id": ident, "args": args}}

def tool_result(name="lookup", ident="one", data=None, **extra):
    """构造历史或当前结果。@param name 名称。@param ident 编号。@param data 业务对象。@param extra 元数据。@return Part。"""
    return {"functionResponse": {"name": name, "id": ident, "response": data or {}, **extra}}

def row(role, *parts):
    """构造消息。@param role 角色。@param parts 分片。@return Gemini 消息。"""
    return {"role": role, "parts": list(parts)}

def run():
    """对照正常、变体和不完整输入。@return 无。"""
    call = row("model", tool_call())
    result = row("user", tool_result())
    cases = {
        "已配对": [call, result],
        "相同名称的两个调用倒序回填": [row("model",tool_call(),tool_call(ident="two")),row("user",tool_result(ident="two"),tool_result())],
        "历史工具ID不同": [call, row("user",tool_result(ident="two"))],
        "历史结果带调度方式": [call, row("user",tool_result(scheduling="WHEN_IDLE"))],
        "历史结果带分块标记": [call, row("user",tool_result(willContinue=False))],
        "历史首条是孤立结果": [result],
        "用户换题后出现迟到结果": [call,row("user",{"text":"另一件事"}),row("model",{"text":"回复"}),result],
        "调用参数内业务键叫inlineData": [row("model",tool_call(schema={"inlineData":"业务字段"})),result],
        "工具结果内业务键叫inlineData": [call,row("user",tool_result(data={"record":{"inlineData":"文本值"}}))],
    }
    for key, sample in cases.items():
        try:
            archive=client_history(sample)
            print(key,"通过","附件数",len(archive.images))
        except InputError as exc:
            print(key,exc.diagnostic_code or str(exc),exc.field)
    defs=[{"functionDeclarations":[{"name":"lookup"}]}]
    for label, conf in (("工具省略模式",{}),("工具显式默认模式",{"mode":"MODE_UNSPECIFIED"})):
        try:
            result=tool_definitions({"tools":defs,"toolConfig":{"functionCallingConfig":conf}})
            print(label,"通过","工具数",len(result))
        except InputError as exc:
            print(label,exc.diagnostic_code or str(exc),exc.field)

if __name__ == "__main__":
    run()
