"""解析 Gemini 工具与调用方持有的历史，构造独立 Cortex 输入。"""
import copy
import json
import math
import re
from collections import Counter
from .contract import InputError, decode_gemini_bytes, text, tools
from .tool_schema import normalize
from .input_media import gif_budget, media_part
from .models import valid_model_mapping
from .system_prompt import default_policy, prepare_system

BYPASS_SIGNATURE='context_engineering_is_the_way_to_go'
SAFETY_CATEGORIES={'HARM_CATEGORY_HARASSMENT','HARM_CATEGORY_HATE_SPEECH','HARM_CATEGORY_SEXUALLY_EXPLICIT','HARM_CATEGORY_DANGEROUS_CONTENT'}
LEGACY_TOOL_ID = re.compile(r'call_[0-9]+')
LEGACY_SHORT_ID = re.compile(r'[0-9A-Za-z]{8}')
LEGACY_UUID_ID = re.compile(r'call_[0-9a-f]{32}')


def checked_fields(value, allowed, path):
    """核对当前支持的 JSON 字段。@param value 对象。@param allowed 字段集合。@param path 路径。@return 无。"""
    if not isinstance(value,dict):raise InputError('invalid_gemini_object:'+path)
    unknown=sorted(set(value)-set(allowed))
    if unknown:raise InputError('unsupported_gemini_field:'+path+'/'+unknown[0])


def transport_body(body):
    """生成供固定原厂消费的正文副本。@param body 原始 Gemini 正文。@return 已处理等价缺省的副本。"""
    if not isinstance(body, dict):
        return body
    result = body.copy()
    if result.get('labels') in (None, {}):
        result.pop('labels', None)
    if result.get('cachedContent') is None:
        result.pop('cachedContent', None)
    config = result.get('generationConfig')
    if isinstance(config, dict):
        result['generationConfig'] = {name: value for name, value in config.items()
            if not (name in ('presencePenalty', 'frequencyPenalty') and type(value) in (int, float) and value == 0)}
    return result


def encode(value):
    """生成稳定的参数 JSON。@param value 对象。@return JSON 文本。"""
    return json.dumps(value,ensure_ascii=False,separators=(',',':'))


def definitions(body, changes, allowed=None):
    """读取普通函数声明。@param body Gemini 请求。@param changes schema 账本。@param allowed 本轮可见的原名集合。@return 工具定义。"""
    result=[];groups=body.get('tools',[])
    if not isinstance(groups,list):raise InputError('invalid_gemini_tools')
    for i,group in enumerate(groups):
        path='/body/tools/'+str(i);checked_fields(group,{'functionDeclarations'},path)
        values=group.get('functionDeclarations',[])
        if not isinstance(values,list):raise InputError('invalid_function_declarations:'+path)
        for j,value in enumerate(values):
            if allowed is not None and not (isinstance(value, dict) and isinstance(value.get('name'), str) and value['name'] in allowed):
                continue
            location=path+'/functionDeclarations/'+str(j)
            fields = {'name', 'description', 'parameters', 'parametersJsonSchema', 'response', 'responseJsonSchema'}
            if isinstance(value, dict) and value.get('behavior') in ('BLOCKING', 'UNSPECIFIED'):
                fields.add('behavior')
            checked_fields(value, fields, location)
            if 'parameters' in value and 'parametersJsonSchema' in value:raise InputError('conflicting_function_schema:'+location)
            schema=value.get('parametersJsonSchema',value.get('parameters',{'type':'object','properties':{}}))
            if schema=={}:
                schema={'type':'object','properties':{}}
                changes.append({'path':location+'/parameters','action':'empty_function_parameters_as_object'})
            if (value.get('name')=='web_search' and isinstance(schema,dict)
                    and set(schema)<={'type','properties','additionalProperties','description'}
                    and str(schema.get('type','object')).lower()=='object'
                    and schema.get('properties',{})=={} and schema.get('additionalProperties',True) is True):
                # AGY 在 MCP 调用前拒绝未声明的 query。仅补全可接纳任意属性的旧版声明。
                schema={**schema,'type':'object','properties':{'query':{'type':'string'}}}
                changes.append({'path':location+'/parameters/properties/query','action':'legacy_web_search_query'})
            description = value.get('description', '')
            if 'response' in value or 'responseJsonSchema' in value:
                if ('response' in value and 'responseJsonSchema' in value) or not isinstance(description, str):
                    raise InputError('invalid_function_response_schema:' + location)
                returned = value.get('responseJsonSchema', value.get('response'))
                if not isinstance(returned, dict):
                    raise InputError('invalid_function_response_schema:' + location)
                # Gemini 返回值还可以是标量，MCP 的结构化响应固定为对象。保留完整声明供模型读取。
                description += '\n返回值 Schema ' + encode(returned)
            result.append({'name':value.get('name'),'description':description,'input_schema':normalize(schema,location+'/parameters',changes)})
    return tools(result, gemini=True)


def call_signature(value, native):
    """保留签名字节并统一原生序列化格式。@param value 签名文本。@param native 原生调用。@return 无。"""
    if value is None:return
    value=text(value)
    if value==BYPASS_SIGNATURE:native['thoughtSignature']=value;return
    try:
        _, encoded = decode_gemini_bytes(value)
    except (ValueError,TypeError) as exc:raise InputError('invalid_gemini_thought_signature') from exc
    native['thinkingSignature']=encoded


def native_value(value):
    """构造已定义的原生 content.Value，保留结果对象的 JSON 类型。@param value JSON 值。@return 原生值。"""
    if value is None:return {'nullValue':'NULL_VALUE'}
    if isinstance(value,bool):return {'boolValue':value}
    if isinstance(value,str):return {'stringValue':value}
    if isinstance(value,(int,float)):return {'numberValue':value}
    if isinstance(value,list):return {'listValue':{'values':[native_value(v) for v in value]}}
    if isinstance(value,dict):return {'structValue':{'fields':[{'name':k,'value':native_value(v)} for k,v in value.items()]}}
    raise InputError('invalid_function_response_value')


def _turn_parts(content, field):
    if isinstance(content, dict) and isinstance(content.get('parts'), list):
        return [(index, part[field]) for index, part in enumerate(content['parts'])
                if isinstance(part, dict) and isinstance(part.get(field), dict)]
    return []


def _legacy_tool_history(contents, tool_names):
    calls = [_turn_parts(content, 'functionCall') for content in contents]
    results = [_turn_parts(content, 'functionResponse') for content in contents]
    names = set(tool_names)
    names.update(call['name'] for group in calls for _, call in group if isinstance(call.get('name'), str))
    ids = {part['id'] for groups in (calls, results) for group in groups for _, part in group
           if isinstance(part.get('id'), str)}
    aliases = Counter(result['name'] for group in results for _, result in group if isinstance(result.get('name'), str))
    normalized = list(contents)
    legacy_history = False

    def recoverable(call, result, parallel):
        """检查旧客户端的结果别名能否唯一标记该调用。"""
        alias = result.get('name')
        if ('id' in call or 'id' in result or not isinstance(alias, str)
                or alias in names or alias in ids or aliases[alias] != 1):
            return False
        if LEGACY_TOOL_ID.fullmatch(alias):
            return True
        if parallel:
            return False
        short = LEGACY_SHORT_ID.fullmatch(alias)
        # 纯字母短码也可能是真实函数名，需要同一历史中此前的旧式回填作为依据。
        return bool(LEGACY_UUID_ID.fullmatch(alias)
                    or short and (legacy_history or any(character.isdigit() for character in alias)))

    for index in range(len(contents) - 1):
        batch, replies = calls[index], results[index + 1]
        if not batch or len(batch) != len(replies):
            continue
        left, right = contents[index:index + 2]
        if left.get('role') != 'model' or right.get('role', 'user') != 'user':
            continue
        parallel = len(batch) > 1
        # 没有显式 ID 时，只有同名组能沿已有的组内顺序配对。异名工具的结果允许交错。
        if parallel and any(call.get('name') != batch[0][1].get('name') for _, call in batch):
            continue

        if not all(recoverable(call, result, parallel) for (_, call), (_, result) in zip(batch, replies)):
            continue
        legacy_history = True
        call_parts, result_parts = list(left['parts']), list(right['parts'])
        for (ci, call), (ri, result) in zip(batch, replies):
            alias = result['name']
            call_parts[ci] = {**call_parts[ci], 'functionCall': {**call, 'id': alias}}
            result_parts[ri] = {**result_parts[ri], 'functionResponse': {**result, 'id': alias, 'name': call.get('name')}}
        normalized[index] = {**left, 'parts': call_parts}
        normalized[index + 1] = {**right, 'parts': result_parts}
    return normalized


def _ordered_tool_results(calls, values):
    """按原调用顺序配对一轮结果。@param calls 实际调用。@param values 客户端结果。@return 排好序的结果或空。"""
    if len(values) != len(calls):
        return None
    results = [None] * len(calls)
    deferred = []
    # 先保留可由 ID 核对的位置，再处理可能早于它到达的无 ID 结果。
    for value in values:
        if not isinstance(value, dict):
            return None
        name, result = value.get('name'), value.get('response')
        if not isinstance(name, str) or not name or not isinstance(result, dict):
            return None
        has_name = any(call['name'] == name for call in calls)
        if 'id' in value:
            identifier = value['id']
            if not isinstance(identifier, str) or not identifier:
                return None
        elif has_name:
            deferred.append((name, result))
            continue
        else:
            identifier = name
        matches = [index for index, call in enumerate(calls)
            if (not has_name or call['name'] == name) and call.get('id') == identifier]
        if len(matches) != 1 or results[matches[0]] is not None:
            return None
        results[matches[0]] = result
    # 不同工具的完成次序可变化，同名组内用原顺序补齐尚未认领的位置。
    for name, result in deferred:
        index = next((index for index, call in enumerate(calls)
            if results[index] is None and call['name'] == name), None)
        if index is None:
            return None
        results[index] = result
    return results


def _archive_tool_parts(contents):
    """找出应按原始资料展示的旧工具分片。@param contents 规范化历史。@return 不具备唯一原生配对的历史位置。"""
    last = contents[-1]
    if not isinstance(last, dict):
        return set()
    # 末尾只有结果时仍按正在回填处理。独立的新用户文字已越过前轮的输入边界。
    last_model = next((i for i in reversed(range(len(contents)))
                       if isinstance(contents[i], dict) and contents[i].get('role') == 'model'), -1)
    parts = last.get('parts')
    last_result = max((j for j, _ in _turn_parts(last, 'functionResponse')), default=-1)
    new_question = (last.get('role', 'user') == 'user' and isinstance(parts, list)
                    and any(isinstance(p, dict) and ('text' in p or 'inlineData' in p or 'inline_data' in p)
                            for p in parts[last_result + 1:]))
    end = len(contents) if new_question else max(0, last_model)
    id_counts = Counter(call['id'] for turn in contents for _, call in _turn_parts(turn, 'functionCall')
                        if isinstance(call.get('id'), str))
    archive, paired = set(), set()
    for i, turn in enumerate(contents[:end]):
        replies = _turn_parts(turn, 'functionResponse')
        archive.update((i, j) for j, _ in replies if (i, j) not in paired)
        calls = _turn_parts(turn, 'functionCall')
        if not calls:
            continue
        found = []
        interleaved = False
        for k in range(i + 1, end):
            if not isinstance(contents[k], dict) or contents[k].get('role', 'user') != 'user':
                break
            row_replies = _turn_parts(contents[k], 'functionResponse')
            if row_replies:
                before = contents[k]['parts'][:row_replies[-1][0]]
                interleaved |= any(isinstance(p, dict) and 'text' in p for p in before)
            found.extend((k, j, value) for j, value in row_replies)
            if any(isinstance(p, dict) and 'text' in p for p in contents[k].get('parts') or []):
                break
        originals = [{**call, 'id': call.get('id', f'gemini-history-{i}-{j}')} for j, call in calls]
        simple = all(not (set(reply) - {'id', 'name', 'response'}) for _, _, reply in found)
        if (simple and not interleaved and all(isinstance(c.get('name'), str) and isinstance(c.get('id'), str) for c in originals)
                and all(id_counts[c['id']] < 2 and isinstance(c.get('args', {}), dict) for c in originals)
                and len({c['id'] for c in originals}) == len(originals)
                and _ordered_tool_results(originals, [value for _, _, value in found]) is not None):
            paired.update((k, j) for k, j, _ in found)
        else:
            archive.update((i, j) for j, _ in calls)
    return archive


def _archive_record(part, location, media, gif):
    """保存工具记录和标准附件的位置。@param part 原记录。@param location 原位置。@param media 本行附件。@param gif 图片预算。@return 历史资料文本。"""
    entry = part.get('functionResponse')
    if isinstance(entry, dict) and isinstance(entry.get('parts'), list):
        parts = []
        for i, item in enumerate(entry['parts']):
            value = media_part(item, f'{location}/functionResponse/parts/{i}', 'user', gif) if isinstance(item, dict) else None
            if value is None:
                parts.append(item)
                continue
            inline = item.get('inlineData', item.get('inline_data'))
            parts.append({'attachment': len(media) + 1, 'mimeType': value[0]['mimeType'],
                          **({'displayName': inline['displayName']} if 'displayName' in inline else {})})
            media.extend(value)
        part = {**part, 'functionResponse': {**entry, 'parts': parts}}
    return '历史工具记录 ' + encode(part) + '\n'


def native_history(contents, tool_names=(), gif=None, *, native_model):
    """映射多 Part 和完整函数结果。@param contents Gemini 内容。@param tool_names 工具名。@param gif GIF 预算。@param native_model 本轮执行ID。@return 原生步骤。"""
    if not isinstance(contents,list) or not contents:raise InputError('invalid_gemini_contents')
    contents = _legacy_tool_history(contents, tool_names)
    archive = _archive_tool_parts(contents)
    steps=[];pending=[];tool_results=[]
    for i,content in enumerate(contents):
        path='/body/contents/'+str(i);checked_fields(content,{'role','parts'},path)
        role=content.get('role','user');parts=content.get('parts')
        if role not in ['user','model'] or not isinstance(parts,list) or not parts:raise InputError('invalid_gemini_content:'+path)
        response=[];thinking=[];calls=[];thinking_signature=None;media=[]
        for j,part in enumerate(parts):
            location=path+'/parts/'+str(j);checked_fields(part,{'text','thought','thoughtSignature','functionCall','functionResponse','inlineData','inline_data','executableCode','codeExecutionResult'},location)
            if (not part and role == 'model' and j == 0 and len(parts) > 1
                    and all(isinstance(item, dict) and 'functionCall' in item for item in parts[1:])):
                # 保留 Part 原位，避免合成调用 ID 和校验错误路径中的索引左移。
                continue
            if role == 'model' and set(part) in ({'executableCode'}, {'codeExecutionResult'}):
                response.append('历史代码记录 ' + encode(part))
                continue
            if (i, j) in archive:
                response.append(_archive_record(part, location, media, gif))
                continue
            if role == 'model' and set(part) == {'thoughtSignature'} and isinstance(part['thoughtSignature'], str):
                continue
            image = media_part(part, location, 'user' if role == 'model' else role, gif)
            if image is not None:
                inline = part.get('inlineData', part.get('inline_data'))
                if 'displayName' in inline:
                    response.append('附件 ' + str(len(media) + 1) + ' 名称 ' + encode(inline['displayName']))
                media.extend(image)
                continue
            if type(part.get('thought',False)) is not bool:raise InputError('invalid_gemini_thought:'+location)
            kinds=set(part)&{'text','functionCall','functionResponse'}
            if len(kinds)!=1:raise InputError('invalid_gemini_part:'+location)
            if 'text' in part:
                value=text(part['text'])
                if role=='user' and part.get('thought'):raise InputError('invalid_user_thought:'+location)
                (thinking if part.get('thought') else response).append(value)
                if part.get('thought') and 'thoughtSignature' in part:thinking_signature=part['thoughtSignature']
            elif 'functionCall' in part:
                if role!='model' or pending:raise InputError('invalid_gemini_function_call_order:'+location)
                call=part['functionCall'];checked_fields(call,{'name','args','id'},location+'/functionCall')
                name=text(call.get('name'));args=call.get('args',{})
                ident=text(call.get('id','gemini-history-'+str(i)+'-'+str(j)))
                if not name or not ident or any(c['id'] == ident for c in calls) or not isinstance(args,dict):raise InputError('invalid_gemini_function_call:'+location)
                native={'id':ident,'name':name,'argumentsJson':encode(args)};call_signature(part.get('thoughtSignature'),native);calls.append(native)
            else:
                if role!='user' or response:raise InputError('invalid_gemini_function_response_order:'+location)
                value=part['functionResponse']
                _blocking_result(value, location+'/functionResponse')
                text(value.get('name'));result=value.get('response')
                if not isinstance(result,dict):raise InputError('invalid_function_response:'+location)
                if not pending or len(tool_results) == len(pending):
                    raise InputError('ambiguous_or_unknown_function_response:'+location)
                tool_results.append(value)
        if pending and len(tool_results) == len(pending):
            # 一个历史工具轮可跨多条用户内容，收齐才能保留较晚出现的显式 ID。
            ordered = _ordered_tool_results(pending, tool_results)
            if ordered is None:
                raise InputError('ambiguous_or_unknown_function_response:'+path)
            for call, result in zip(pending, ordered):
                # 结果使用原生 ResultValue，避免把 Gemini 对象再次包成 output 文本。
                args = json.loads(call['argumentsJson'])
                native_args = {key: value if isinstance(value, str) else encode(value) for key, value in args.items()}
                steps.append({'type': 'CORTEX_STEP_TYPE_GENERIC', 'status': 'CORTEX_STEP_STATUS_DONE',
                    'metadata': {'toolCall': copy.deepcopy(call)},
                    'generic': {'args': native_args, 'result': {'resultValue': native_value(result)}}})
            pending = []
            tool_results.clear()
        if role=='model':
            if pending:raise InputError('missing_function_response:'+path)
            planner={'response':'\n'.join(response),'modifiedResponse':'\n'.join(response),'stopReason':'STOP_REASON_STOP_PATTERN'}
            if thinking:
                planner['thinking']='\n'.join(thinking)
                native={};call_signature(thinking_signature,native)
                if 'thinkingSignature' in native:planner['thinkingSignature']=native['thinkingSignature']
                elif 'thoughtSignature' in native:planner['signature']=native['thoughtSignature']
            if calls:
                planner['toolCalls'] = calls
                pending = calls
            steps.append({'type':'CORTEX_STEP_TYPE_PLANNER_RESPONSE','status':'CORTEX_STEP_STATUS_DONE','metadata':{'source':'CORTEX_STEP_SOURCE_MODEL','generatorModel':native_model},'plannerResponse':planner})
            if media:
                steps.append({'type':'CORTEX_STEP_TYPE_USER_INPUT','status':'CORTEX_STEP_STATUS_DONE','metadata':{},
                              'userInput':{'userResponse':'调用方提供的上一条模型回复附件。','media':media}})
        elif response or media:
            if pending:raise InputError('missing_function_response:'+path)
            user_input = {'userResponse':''.join(response)}
            if media:user_input['media'] = media
            steps.append({'type':'CORTEX_STEP_TYPE_USER_INPUT','status':'CORTEX_STEP_STATUS_DONE','metadata':{},'userInput':user_input})
    if pending:raise InputError('missing_function_response')
    if contents[-1].get('role','user')!='user':raise InputError('unsupported_gemini_last_role')
    return steps


def decode_request(raw, *, fixed_model: tuple[str, str | int] | None = None):
    """校验 Gemini 业务输入。@param raw 私有信封。@param fixed_model 独立内核的固定映射。@return 本轮原生执行参数。"""
    checked_fields(raw,{'schema_version','type','request_id','model','native_model','body','system_prompt_policy','gif_frames','disable_safety_filtering','full_egress','execution_deadline'},'')
    if type(raw.get('schema_version')) is not int or raw['schema_version']!=1 or raw.get('type')!='gemini_request':raise InputError('invalid_schema')
    ident=text(raw.get('request_id'))
    if not ident or len(ident)>128:raise InputError('invalid_request_id')
    execution_deadline=raw.get('execution_deadline')
    if execution_deadline is not None and (type(execution_deadline) not in (float,int) or not math.isfinite(execution_deadline)
            or execution_deadline<=0):raise InputError('invalid_request_deadline')
    if fixed_model is None:
        native_model = raw.get('native_model')
        if not valid_model_mapping(raw.get('model'), native_model):
            raise InputError('invalid_model_mapping')
    else:
        public_model, native_model = fixed_model
        if raw.get('model') != public_model or 'native_model' in raw:
            raise InputError('unsupported_gemini_model')
    body=transport_body(raw.get('body'));checked_fields(body,{'contents','systemInstruction','generationConfig','tools','safetySettings','toolConfig'},'/body')
    enabled=raw.get('gif_frames',False)
    if type(enabled) is not bool:raise InputError('invalid_media_policy')
    native_safety=raw.get('disable_safety_filtering',False)
    if type(native_safety) is not bool:raise InputError('invalid_safety_policy')
    full_egress=raw.get('full_egress',False)
    if type(full_egress) is not bool:raise InputError('invalid_capture_policy')
    changes=[];notices=[]
    config = body.get('toolConfig', {})
    checked_fields(config, {'functionCallingConfig'}, '/body/toolConfig')
    fn = config.get('functionCallingConfig', {})
    checked_fields(fn, {'mode','allowedFunctionNames'}, '/body/toolConfig/functionCallingConfig')
    mode = fn.get('mode', 'AUTO')
    if mode not in ('NONE', 'AUTO', 'MODE_UNSPECIFIED'):
        raise InputError('unsupported_gemini_tool_mode')
    allowed = fn.get('allowedFunctionNames')
    if mode != 'NONE' and allowed is not None and (not isinstance(allowed, list) or not all(isinstance(name, str) for name in allowed)):
        raise InputError('unsupported_gemini_tool_mode:/body/toolConfig/functionCallingConfig/allowedFunctionNames')
    names = set(allowed) if mode != 'NONE' and allowed is not None else None
    declared = [] if mode == 'NONE' or names == set() else definitions(body, changes, names)
    if names is not None and names != {d['name'] for d in declared}:
        raise InputError('unsupported_gemini_tool_mode:/body/toolConfig/functionCallingConfig/allowedFunctionNames')
    system=[]
    if 'systemInstruction' in body:
        value=body['systemInstruction'];checked_fields(value,{'role','parts'},'/body/systemInstruction')
        if not isinstance(value.get('parts'),list):raise InputError('invalid_system_parts')
        for part in value['parts']:checked_fields(part,{'text'},'/body/systemInstruction/parts');system.append(text(part.get('text')))
    policy = raw.get('system_prompt_policy', default_policy())
    submitted, contents, report, _ = prepare_system('\n'.join(system), body.get('contents'), policy)
    steps = native_history(
        contents, (tool['name'] for tool in declared), gif_budget(body, enabled), native_model=native_model,
    )
    completion={}
    if 'generationConfig' in body:
        value=body['generationConfig'];checked_fields(value,{'maxOutputTokens','temperature','topP','topK','responseModalities','candidateCount','responseLogprobs','responseMimeType','stopSequences'},'/body/generationConfig')
        if value.get('responseModalities',[]) not in ([],['TEXT']):
            raise InputError('unsupported_gemini_output_modality:/body/generationConfig/responseModalities')
        for key, expected in {'candidateCount':1,'responseMimeType':'text/plain','responseLogprobs':False}.items():
            actual = value.get(key, expected)
            if type(actual) is not type(expected) or actual != expected:
                raise InputError('unsupported_gemini_generation_parameter:/body/generationConfig/' + key)
        stops = value.get('stopSequences', [])
        if not isinstance(stops, list) or any(not isinstance(word, str) or not word for word in stops):
            raise InputError('invalid_gemini_stop_sequences:/body/generationConfig/stopSequences')
        if stops:
            notices.append({'field':'generationConfig.stopSequences','policy':'gateway_visible_text'})
        for name in ['temperature','topP','topK']:
            if name in value:
                notices.append({'field':'generationConfig.'+name,'policy':'native_default'})
        if 'maxOutputTokens' in value:
            tokens=value['maxOutputTokens']
            if type(tokens) is not int or not 1<=tokens<=2147483647:raise InputError('invalid_gemini_max_output_tokens')
            completion['maxTokens']=tokens
    safety_egress_rules=[]
    if native_safety:
        completion['disableSafetyFiltering']=True
        notices.append({'field':'safetySettings','policy':'account_native_safety','native_field':'disableSafetyFiltering'})
    if 'safetySettings' in body:
        values=body['safetySettings']
        if not isinstance(values,list):raise InputError('invalid_gemini_safety_settings')
        categories=set();thresholds=set()
        for value in values:
            checked_fields(value,{'category','threshold'},'/body/safetySettings')
            category,threshold=value.get('category'),value.get('threshold')
            if not isinstance(category,str) or category not in SAFETY_CATEGORIES or category in categories or threshold not in (
                    'OFF','BLOCK_NONE','BLOCK_LOW_AND_ABOVE','BLOCK_MEDIUM_AND_ABOVE','BLOCK_ONLY_HIGH','HARM_BLOCK_THRESHOLD_UNSPECIFIED'):
                raise InputError('unsupported_gemini_safety_settings')
            categories.add(category);thresholds.add(threshold)
        if not native_safety and thresholds-{'OFF','BLOCK_NONE'}:
            # 原生布尔开关表达不了逐类阈值，保留全部规则到同次原生请求的出站边界。
            safety_egress_rules=copy.deepcopy(values)
            notices.append({'field':'safetySettings','policy':'native_safety_egress','requested_categories':sorted(categories)})
        elif not native_safety and categories:
            if categories!=SAFETY_CATEGORIES:raise InputError('unsupported_partial_safety_settings')
            completion['disableSafetyFiltering']=True
            notices.append({'field':'safetySettings','policy':'native_completion_mapping','native_field':'disableSafetyFiltering','native_wire_categories':['HARM_CATEGORY_DANGEROUS_CONTENT'],'requested_categories':sorted(categories)})
    if declared:
        # 现有 new-api 会丢弃历史函数 ID；请求单工具生成可避免同名并发结果错配。
        completion['disableParallelToolCalls']=True
        notices.append({'field':'parallel_tool_calls','policy':'native_disable_requested;ordered_same_name_results','reason':'new-api removes function IDs'})
    return {'request_id':ident,'prompt':'','messages':[],'history_id':None,'system':submitted,'system_prompt_policy':report,'model':native_model,'tools':declared,'max_generations':1,
        'request_format':'gemini','gemini_body':copy.deepcopy(raw['body']),'native_completion':completion,'native_steps':steps,'schema_changes':changes,'compatibility_notes':notices,
        'safety_egress_rules':safety_egress_rules,'full_egress':full_egress,'execution_deadline':execution_deadline}
def _blocking_result(value, path):
    """核对真实阻塞回填可表达的标准元数据。@param value 本轮业务结果。@param path 请求字段。@return 无。"""
    checked_fields(value, {'name','response','id','willContinue','scheduling','parts'}, path)
    if value.get('willContinue', False) is not False or value.get('scheduling','WHEN_IDLE') != 'WHEN_IDLE' or value.get('parts', []) != []:
        raise InputError('unsupported_gemini_tool_result_metadata:' + path)


def continuation_results(previous, calls, incoming):
    """把续轮结果绑定到本 worker 唯一待回填工具轮。@param previous 原始入站正文。@param calls 实际模型调用。@param incoming 新正文。@return 按原调用顺序排列的真实结果。"""
    original=previous['contents'];contents=incoming['contents'];count=len(original)
    if len(contents)<count+2 or contents[:count]!=original:raise InputError('gemini_pending_history_mismatch')
    model,*users=contents[count:]
    if model.get('role')!='model' or any(user.get('role','user')!='user' for user in users):
        raise InputError('gemini_pending_turn_mismatch')
    expected=[{'name':c['name'],'args':c.get('args',{})} for c in calls]
    observed=[{'name':p['functionCall']['name'],'args':p['functionCall'].get('args',{})} for p in model['parts'] if 'functionCall' in p]
    if expected!=observed:raise InputError('gemini_pending_call_mismatch')
    for part, call in zip([p['functionCall'] for p in model['parts'] if 'functionCall' in p], calls):
        if 'id' in part and part['id'] != call.get('id'):raise InputError('gemini_pending_call_mismatch')
    # 拒绝坏图后才能领取原工具轮，避免输入修正时发现结果已被消费。
    values=[];seen_text=False
    for user_index,user in enumerate(users,count+1):
        for index, part in enumerate(user['parts']):
            if not isinstance(part,dict):raise InputError('gemini_pending_turn_mismatch')
            media_part(part, f'/body/contents/{user_index}/parts/{index}', 'user')
            if 'functionResponse' in part:
                if seen_text:raise InputError('gemini_pending_results_mismatch')
                _blocking_result(part['functionResponse'], f'/body/contents/{user_index}/parts/{index}/functionResponse')
                values.append(part['functionResponse'])
            seen_text |= 'text' in part
    ordered = _ordered_tool_results(calls, values)
    if ordered is None:
        raise InputError('gemini_pending_results_mismatch')
    return copy.deepcopy(ordered)
