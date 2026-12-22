"""把 Gemini 工具参数映射到原生 JSON Schema，并保留约束改写账本。"""
import copy
from hashlib import sha256
import re
from .contract import InputError

TOKEN_PATTERN='^[A-Za-z0-9_=-]{1,4096}$'


def _normalize_array_items(schema, path, changes):
    items = schema.get('items')
    tuple_key = 'prefixItems' if isinstance(schema.get('prefixItems'), list) else 'items'
    members = schema.get(tuple_key)
    # AGY 会省略裸空对象；单分支空 schema 保持任意 JSON 值，并让原生模型收到 items 字段。
    unrestricted = {'anyOf': [{}]}
    if not isinstance(members, list):
        if isinstance(items, dict) and items:
            schema['items'] = normalize(items, path + '/items', changes)
        elif items is None or isinstance(items, bool) or items == {}:
            if items is False:
                schema['maxItems'] = 0
            schema['items'] = unrestricted
            changes.append({'path': path + '/items', 'action': 'array_items_as_schema'})
        return

    schema.pop(tuple_key)
    tail_key = 'additionalItems' if tuple_key == 'items' else 'items'
    tail = schema.pop(tail_key, None)
    options = []
    limit = len(members)
    maximum = schema.get('maxItems')
    # Gemini 的 int64 字段也可用十进制字符串表示，闭合元组应保留这类更严格的上限。
    if isinstance(maximum, str) and len(maximum) <= 19 and maximum.isascii() and maximum.isdecimal():
        maximum = int(maximum)
    reachable = members[:maximum] if type(maximum) is int and maximum >= 0 else members
    for index, member in enumerate(reachable):
        if member is False:
            # 第一个不可能匹配的位置之后，数组也不能再有元素。
            limit, tail = index, False
            break
        option = {} if member is True else normalize(member, path + f'/{tuple_key}/{index}', changes)
        if option not in options:
            options.append(option)

    if tail is False:
        schema['maxItems'] = min(maximum, limit) if type(maximum) is int else limit
    elif type(maximum) is not int or maximum > limit:
        option = {} if tail is None or tail is True else normalize(tail, path + '/' + tail_key, changes)
        if option not in options:
            options.append(option)

    # 原生 items 只能使用一个 schema；联合保留所有元素类型，闭合元组用原上限限制长度。
    if not options or {} in options:
        schema['items'] = unrestricted
    else:
        schema['items'] = options[0] if len(options) == 1 else {'anyOf': options}
    changes.append({'path': path + '/' + tuple_key, 'action': 'tuple_as_array_items'})


def normalize(schema, path='', changes=None):
    """规范化类型及 AGY 不支持的工具约束。@param schema 参数 schema。@param path JSON 路径。@param changes 变更账本。@return 独立 schema。"""
    if changes is None:changes=[]
    if type(schema) is bool:
        return schema
    if not isinstance(schema,dict):raise InputError('invalid_tool_schema:'+path)
    result=copy.deepcopy(schema)
    # MCP 参数根必须是对象。本地引用的对象也可提供该类型及字段，引用约束仍保留。
    target, visited = schema, set()
    while isinstance(target, dict) and isinstance(target.get('$ref'), str):
        ref = target['$ref']
        if not ref.startswith('#/') or ref in visited:
            break
        visited.add(ref)
        target = schema
        for token in ref[2:].split('/'):
            target = target.get(token.replace('~1', '/').replace('~0', '~')) if isinstance(target, dict) else None
    if visited and isinstance(target, dict) and str(target.get('type')).lower() == 'object':
        result.setdefault('type', 'object')
        if isinstance(target.get('properties'), dict):
            properties = result.get('properties', {})
            if not isinstance(properties, dict):
                raise InputError('invalid_schema_properties:' + path)
            result['properties'] = {**target['properties'], **properties}
        if 'required' in target and 'required' not in result:
            result['required'] = copy.deepcopy(target['required'])
    kind=result.get('type')
    if isinstance(kind,str) and kind.lower() in ['object','array','string','number','integer','boolean','null']:
        result['type']=kind.lower()
        if kind!=result['type']:changes.append({'path':path+'/type','action':'gemini_type_to_json_schema'})
    constant = result.get('const')
    if isinstance(constant, str):
        if 'enum' in result and (not isinstance(result['enum'], list) or constant not in result['enum']):
            raise InputError('invalid_tool_schema:' + path + '/const')
        result['enum'] = [result.pop('const')]
        result.setdefault('type', 'string')
        changes.append({'path': path + '/const', 'action': 'string_const_as_enum'})
    if result.get('pattern')==TOKEN_PATTERN:
        # Go RE2 限制单个量词的计数；长度约束与字符约束分开后保持交集语义。
        result['pattern']='^[A-Za-z0-9_=-]+$'
        result['minLength']=max(result.get('minLength',0),1)
        result['maxLength']=min(result.get('maxLength',4096),4096)
        changes.append({'path':path+'/pattern','action':'equivalent_pattern_and_length','minLength':result['minLength'],'maxLength':result['maxLength']})
    pattern=result.get('pattern')
    for count in [1,2]:
        escape='\\'*count
        guard='(?!'+escape+'.'+escape+'.?(?:'+escape+'/|$))'
        characters='[A-Za-z0-9_'+escape+'-.~:@+]'
        single='^'+guard+characters+'{1,200}$'
        collection='^'+guard+characters+'{1,200}(?:'+escape+'/'+guard+characters+'{1,200}){0,14}$'
        if pattern not in [single,collection]:continue
        # RE2 不支持负向前瞻；JSON Schema 的合取与 not 保留相同排除条件。
        exclusion='^'+escape+'.'+escape+'.?(?:'+escape+'/|$)'
        result['pattern']=pattern.replace(guard,'')
        rules=[]
        if pattern==collection:
            result['pattern']=result['pattern'].replace('{0,14}','*')
            exclusion='(?:^|'+escape+'/)'+escape+'.'+escape+'.?(?:'+escape+'/|$)'
            rules.append({'not':{'pattern':'(?:'+escape+'/[^/]*){15}'}})
        rules.append({'not':{'pattern':exclusion}})
        result.setdefault('allOf',[]).extend(rules)
        changes.append({'path':path+'/pattern','action':'lookahead_as_schema_not','segment_limit':15 if pattern==collection else 1})
        break
    props=result.get('properties')
    if props is not None:
        if not isinstance(props,dict):raise InputError('invalid_schema_properties:'+path)
        result['properties']={k:normalize(v,path+'/properties/'+k,changes) for k,v in props.items()}
    is_array = result.get('type') == 'array'
    for key in ['items','additionalProperties','contains','not','if','then','else','propertyNames']:
        if is_array and key == 'items':continue
        if isinstance(result.get(key),dict):result[key]=normalize(result[key],path+'/'+key,changes)
    for key in ['anyOf','oneOf','allOf','prefixItems']:
        if is_array and key == 'prefixItems':continue
        if isinstance(result.get(key),list):result[key]=[normalize(v,path+'/'+key+'/'+str(i),changes) for i,v in enumerate(result[key])]
    for key in ['$defs','definitions','patternProperties','dependentSchemas']:
        if isinstance(result.get(key),dict):result[key]={k:normalize(v,path+'/'+key+'/'+k,changes) for k,v in result[key].items()}
    if is_array:
        _normalize_array_items(result, path, changes)
    return result


def _wrap_caller_schema(schema):
    inner = copy.deepcopy(schema)
    outer = {k: inner.pop(k) for k in ('$id', '$schema', '$defs', 'definitions') if k in inner}

    def relocate(node):
        if not isinstance(node, dict) or '$id' in node:
            return
        # 只重定位本资源内的 Schema 指针。业务示例、默认值和有独立标识的子文档保持原值。
        for key in ('$ref', '$dynamicRef', '$recursiveRef'):
            ref = node.get(key)
            if isinstance(ref, str) and (ref == '#' or ref.startswith('#/')):
                first = ref[2:].split('/', 1)[0]
                if first not in outer:
                    node[key] = '#/properties/arguments' + ref[1:]
        for key in ('properties','patternProperties','$defs','definitions','dependentSchemas'):
            if isinstance(node.get(key), dict):
                for child in node[key].values():
                    relocate(child)
        for key in ('items','not','if','then','else','additionalProperties','contains','propertyNames',
                    'unevaluatedProperties','unevaluatedItems','additionalItems','anyOf','allOf','oneOf','prefixItems'):
            children = node.get(key)
            for child in children if isinstance(children, list) else (children,):
                relocate(child)

    relocate(inner)
    for key in ('$defs','definitions'):
        for child in outer.get(key, {}).values():
            relocate(child)
    return {**outer, 'type':'object', 'properties':{'arguments':inner}, 'required':['arguments']}


def mcp_declarations(definitions, max_name_length=64):
    """为固定原厂登记独立的工具名称和参数。@param definitions MCP 格式的公开声明。
    @param max_name_length 留给 MCP 声明中的工具名的长度。@return 原厂声明和本轮可逆名称表。
    """
    occupied = {d['name'] for d in definitions}
    aliases = {}
    for name in sorted(occupied):
        if len(name) <= max_name_length and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]*', name):
            aliases[name] = name
        else:
            base = 'fn_' + sha256(name.encode()).hexdigest()[:32]
            alias = base
            suffix = 0
            while alias in occupied:
                suffix += 1
                alias = f'{base}_{suffix}'
            occupied.add(alias)
            aliases[name] = alias
    registered, public = [], {}
    for tool in definitions:
        name = tool['name']
        wire = aliases[name]
        schema = tool['inputSchema']
        wrapped = 'toolSummary' in schema.get('properties', {})
        description = tool['description']
        if name != wire:
            description = '调用方工具 ' + name + '\n' + description
        if wrapped:
            # 整个业务对象放入独立参数，同名摘要和嵌套业务键均能按原值往返。
            schema = _wrap_caller_schema(schema)
        registered.append({**tool, 'name':wire, 'description':description, 'inputSchema':schema})
        public[wire] = (name, wrapped)
    return registered, public


def extend_mcp_declarations(existing_names, definitions, max_name_length=64):
    """在冻结的首轮名称表基础上，仅对新增调用方工具分配不漂移、不碰撞的可逆 wire 名称与包装 Schema。
    @param existing_names 既有 wire->(original, wrapped) 映射（绝不改写其已有条目）。
    @param definitions 新增的标准化 MCP 工具声明列表。
    @param max_name_length 留给 MCP 声明中工具名的最大长度。
    @return (新增原厂声明列表, 新增 wire->(original, wrapped) 映射)。
    """
    occupied = set(existing_names)
    existing_originals = {orig for orig, _ in existing_names.values()}
    registered, added = [], {}
    for tool in definitions:
        name = tool['name']
        if name in existing_originals:
            continue
        if len(name) <= max_name_length and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]*', name) and name not in occupied:
            wire = name
        else:
            base = 'fn_' + sha256(name.encode()).hexdigest()[:32]
            wire = base
            suffix = 0
            while wire in occupied:
                suffix += 1
                wire = f'{base}_{suffix}'
        occupied.add(wire)
        existing_originals.add(name)
        schema = tool['inputSchema']
        wrapped = 'toolSummary' in schema.get('properties', {})
        description = tool['description']
        if name != wire:
            description = '调用方工具 ' + name + '\n' + description
        if wrapped:
            # 与首轮注册保持同口径，嵌套业务对象保护同名 toolSummary 原值往返。
            schema = _wrap_caller_schema(schema)
        registered.append({**tool, 'name': wire, 'description': description, 'inputSchema': schema})
        added[wire] = (name, wrapped)
    return registered, added


def caller_arguments(mapping, name, arguments):
    """还原原工具名和业务入参。@param mapping 本轮冻结名称表。@param name 原厂工具名。@param arguments 实收参数。@return 原名和原参数。"""
    original, wrapped = mapping[name]
    if wrapped:
        if set(arguments) != {'arguments'} or not isinstance(arguments['arguments'], dict):
            raise InputError('invalid_caller_arguments')
        arguments = arguments['arguments']
    return original, arguments
