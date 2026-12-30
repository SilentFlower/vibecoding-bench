"""使用合成输入及真实解码逻辑核对共享 AGY 契约、目录、媒体及工具 Schema 边界，模型提交为零。"""
import base64
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path

from agy_runtime import gemini_contract
from agy_runtime.contract import InputError, request
from agy_runtime.models import decode_catalog, decode_media_support, decode_png_support
from agy_runtime.process_memory import cgroup_memory
from agy_runtime.tool_schema import normalize


class AgyRuntimeTests(unittest.TestCase):
    """验证保留的共享协议、模型目录、媒体能力与工具规范化边界。"""

    def setUp(self):
        """建立独立临时根及固定模型。@return 无。"""
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.fixed_model = ('gemini-synthetic', 'MODEL_PLACEHOLDER_M36')

    def test_gemini_text_modality_uses_native_default(self):
        """确认显式文本输出沿用默认行为，图片和音频仍保留字段级错误。@return 无。"""
        raw = {'schema_version': 1, 'type': 'gemini_request', 'request_id': 'modalities',
               'model': 'gemini-synthetic', 'body': {'contents': [{'parts': [{'text': '合成请求'}]}]}}
        expected = gemini_contract.decode_request(raw, fixed_model=self.fixed_model)['native_completion']
        for modalities in ([], ['TEXT']):
            raw['body']['generationConfig'] = {'responseModalities': modalities}
            self.assertEqual(gemini_contract.decode_request(raw, fixed_model=self.fixed_model)['native_completion'], expected)
        for modalities in (None, 'TEXT', ['IMAGE'], ['TEXT', 'AUDIO']):
            raw['body']['generationConfig'] = {'responseModalities': modalities}
            with self.subTest(modalities=modalities), self.assertRaisesRegex(
                    InputError, 'unsupported_gemini_output_modality:/body/generationConfig/responseModalities'):
                gemini_contract.decode_request(raw, fixed_model=self.fixed_model)

    def test_gemini_normalizes_nested_array_items_and_string_const(self):
        """从 Gemini 两类工具声明保留已知类型，并记录真实缺项与常量改写位置。@return 无。"""
        schema = {'type': 'OBJECT', 'properties': {'query': {'type': 'OBJECT', 'properties': {
            'where': {'type': 'ARRAY', 'items': {'type': 'ARRAY'}},
            'tags': {'type': 'ARRAY', 'items': {'type': 'STRING'}},
            'action': {'const': 'query', 'enum': ['query', 'list']},
            'revision': {'type': 'INTEGER', 'const': 7},
        }}}}
        raw = {'schema_version': 1, 'type': 'gemini_request', 'request_id': 'tool-schema',
            'model': 'gemini-synthetic', 'body': {'contents': [{'parts': [{'text': '合成请求'}]}],
                'tools': [{'functionDeclarations': [{'name': 'tool_' + key, key: schema}
                    for key in ('parameters', 'parametersJsonSchema')]}]}}
        original = copy.deepcopy(raw)
        decoded = gemini_contract.decode_request(raw, fixed_model=self.fixed_model)
        for tool in decoded['tools']:
            query = tool['input_schema']['properties']['query']['properties']
            self.assertEqual(query['where']['items']['items'], {'anyOf': [{}]})
            self.assertEqual(query['tags']['items'], {'type': 'string'})
            self.assertEqual(query['action'], {'type': 'string', 'enum': ['query']})
            self.assertEqual(query['revision'], {'type': 'integer', 'const': 7})
            changes = []
            self.assertEqual(normalize(tool['input_schema'], changes=changes), tool['input_schema'])
            self.assertEqual(changes, [])
        self.assertEqual(raw, original)
        for action, suffix in (('array_items_as_schema', '/properties/query/properties/where/items/items'),
                ('string_const_as_enum', '/properties/query/properties/action/const')):
            self.assertEqual(sum(item['action'] == action and item['path'].endswith(suffix)
                for item in decoded['schema_changes']), 2)

    def test_schema_preserves_tuple_types_and_closed_length(self):
        """新版和旧版闭合元组保留候选类型与长度，显式允许的尾部仍可传递。@return 无。"""
        elements = [{'type': 'string'}, {'const': 'eq'}, {'type': 'number'}, {'type': 'boolean'}]
        expected = {'type': 'array', 'minItems': 2, 'maxItems': 4, 'items': {'anyOf': [
            {'type': 'string'}, {'type': 'string', 'enum': ['eq']}, {'type': 'number'}, {'type': 'boolean'}]}}
        for tuple_schema in ({'prefixItems': elements, 'items': False},
                {'items': elements, 'additionalItems': False}):
            changes = []
            actual = normalize({'type': 'array', 'minItems': 2, 'maxItems': 9, **tuple_schema},
                '/where/items', changes)
            self.assertEqual(actual, expected)
            self.assertTrue(any(item['action'] == 'tuple_as_array_items' for item in changes))
            self.assertEqual(normalize(actual), actual)
        self.assertEqual(normalize({'type': 'ARRAY', 'prefixItems': [{'type': 'STRING'}],
            'items': {'type': 'BOOLEAN'}})['items'], {'anyOf': [{'type': 'string'}, {'type': 'boolean'}]})
        self.assertEqual(normalize({'type': 'array', 'prefixItems': elements, 'maxItems': 1})['items'], {'type': 'string'})
        self.assertEqual(normalize({'type': 'array', 'prefixItems': elements, 'items': False, 'maxItems': '1'}),
            {'type': 'array', 'maxItems': 1, 'items': {'type': 'string'}})
        self.assertEqual(normalize({'type': 'array', 'prefixItems': elements})['items'], {'anyOf': [{}]})
        self.assertEqual(normalize({'type': 'array', 'items': False}),
            {'type': 'array', 'maxItems': 0, 'items': {'anyOf': [{}]}})

    def test_schema_rejects_conflicting_string_const_and_enum(self):
        """不扩大互相矛盾的约束，并保留实际拒绝路径。@return 无。"""
        with self.assertRaisesRegex(InputError, 'invalid_tool_schema:/action/const'):
            normalize({'const': 'query', 'enum': ['list']}, '/action')

    def test_cgroup_versions_keep_ram_swap_and_unknown_limits_distinct(self):
        """真实文件覆盖v1/v2预算、无限哨兵、损坏及未知，防止合法环境被拒绝。@return 无。"""
        for version,relative in [('cgroup_v2','v2'),('cgroup_v1','v1/memory'),('cgroup_v1','flat')]:
            directory=self.root/relative
            directory.mkdir(parents=True)
            files={'memory.max':'805306368','memory.current':'100','memory.peak':'120','memory.swap.current':'7'} if version=='cgroup_v2' else {
                'memory.limit_in_bytes':'805306368','memory.usage_in_bytes':'100','memory.max_usage_in_bytes':'120','memory.memsw.usage_in_bytes':'107'}
            for name,value in files.items():(directory/name).write_text(value)
            root=directory.parent if relative=='v1/memory' else directory
            self.assertEqual(cgroup_memory(root),{'source':version,'max_bytes':805306368,'current_bytes':100,'peak_bytes':120,'swap_bytes':7})
            limit=directory/('memory.max' if version=='cgroup_v2' else 'memory.limit_in_bytes')
            limit.write_text('max' if version=='cgroup_v2' else '9223372036854771712')
            self.assertEqual(cgroup_memory(root)['max_bytes'],'unlimited')
            for invalid in ['0','-1','损坏']:
                limit.write_text(invalid)
                self.assertIsNone(cgroup_memory(root)['max_bytes'])
            limit.unlink()
            self.assertIsNone(cgroup_memory(root)['max_bytes'])
        self.assertEqual(cgroup_memory(self.root/'missing')['source'],'unknown')

    def test_legacy_web_search_query_respects_explicit_schema(self):
        """兼容线上空查询声明并保留闭合或自定义属性。@return 无。"""
        for schema, expected in [
                ({},{'query':{'type':'string'}}),
                ({'type':'OBJECT','properties':{}},{'query':{'type':'string'}}),
                ({'type':'object','properties':{},'additionalProperties':False},{}),
                ({'type':'object','properties':{'term':{'type':'string'}}},{'term':{'type':'string'}})]:
            definition={'name':'web_search','parameters':schema}
            body={'tools':[{'functionDeclarations':[definition]}]}
            before=copy.deepcopy(body)
            normalized=gemini_contract.definitions(body,[])[0]['input_schema']
            self.assertEqual(normalized.get('properties',{}),expected)
            self.assertEqual(body,before)

    def test_temperature_and_top_p_use_native_default_without_changing_input(self):
        """兼容字段保留入站记录，执行配置沿原生默认。@return 无。"""
        body = {'contents': [{'role': 'user', 'parts': [{'text': '合成问题'}]}],
            'generationConfig': {'temperature': 0.2, 'topP': 0.8, 'maxOutputTokens': 128}}
        original = copy.deepcopy(body)
        result = gemini_contract.decode_request({'schema_version': 1, 'type': 'gemini_request',
            'request_id': 'synthetic-request', 'model': 'gemini-synthetic', 'body': body}, fixed_model=self.fixed_model)
        self.assertEqual(body, original)
        self.assertEqual(result['native_completion'], {'maxTokens': 128})
        self.assertEqual({item['field'] for item in result['compatibility_notes']},
            {'generationConfig.temperature', 'generationConfig.topP'})

    def test_catalog_selects_real_native_id_for_claude_and_gemini(self):
        """按目录的执行ID选择内核模型，保持账号平台独立。@return 无。"""
        mapping = decode_catalog({'response': json.dumps({'models': {
            'claude-synthetic': {'model': 'MODEL_PLACEHOLDER_M320'},
            'gemini-synthetic': {'model': 'MODEL_PLACEHOLDER_M36'}}})})
        value = gemini_contract.decode_request({'schema_version': 1, 'type': 'gemini_request',
            'request_id': 'claude-request', 'model': 'claude-synthetic', 'native_model': mapping['claude-synthetic'],
            'body': {'contents': [{'parts': [{'text': '合成输入'}]}]}})
        self.assertEqual(value['model'], 'MODEL_PLACEHOLDER_M320')
        with self.assertRaises(ValueError):
            decode_catalog({'response': {'models': {'claude-unknown': {}}}})

    def test_png_directory_uses_verified_model_and_known_flags(self):
        """目录只为已核对的模型报告明确能力。@return 无。"""
        entries = {
            'gemini-yes': {'model': 1, 'supportsImages': False, 'supportedMimeTypes': {'image/png': True}},
            'gemini-no': {'model': 2, 'supportsImages': False},
            'gemini-unknown': {'model': 3},
            'gemini-different': {'model': 4, 'supportsImages': True},
            'gemini-general': {'model': 6, 'supportsImages': True, 'supportedMimeTypes': {'image/png': False}},
        }
        mapping = {'gemini-yes': 1, 'gemini-no': 2, 'gemini-unknown': 3, 'gemini-different': 5, 'gemini-general': 6}
        self.assertEqual(decode_png_support({'response': {'models': entries}}, mapping),
            {'gemini-yes': True, 'gemini-no': False, 'gemini-general': True})

    def test_media_capabilities_do_not_infer_audio_or_video_from_images(self):
        """按实际型号登记各 MIME，图片通用能力只覆盖图片。@return 无。"""
        directory = {'response': {'models': {'gemini-synthetic': {'model': 36, 'supportsImages': True,
            'supportedMimeTypes': {'audio/wav': True, 'video/mp4': False}}}}}
        supported = decode_media_support(directory, {'gemini-synthetic': 36})['gemini-synthetic']
        self.assertTrue(supported['image/jpeg'])
        self.assertTrue(supported['image/gif'])
        self.assertTrue(supported['audio/wav'])
        self.assertFalse(supported['video/mp4'])
        self.assertNotIn('application/pdf', supported)

    def test_media_capabilities_support_wildcards_normalization_and_video_nonempty(self):
        """核对 video/* 与 */* 通配匹配、大小写/参数归一化、精确 false 优先及 4 种视频仅验非空字节。@return 无。"""
        from agy_runtime import input_media

        directory = {'response': {'models': {
            'gemini-wild': {
                'model': 36,
                'supportsImages': False,
                'supportedMimeTypes': {
                    'VIDEO/*': True,
                    'Video/WebM; codecs=vp9': False,
                },
            },
            'gemini-all': {
                'model': 37,
                'supportedMimeTypes': {
                    '*/*': True,
                    'video/x-msvideo': False,
                },
            },
        }}}
        decoded = decode_media_support(directory, {'gemini-wild': 36, 'gemini-all': 37})
        wild = decoded['gemini-wild']
        self.assertTrue(wild['video/mp4'])
        self.assertTrue(wild['video/quicktime'])
        self.assertTrue(wild['video/x-msvideo'])
        self.assertFalse(wild['video/webm'])
        self.assertNotIn('application/pdf', wild)
        self.assertFalse(wild['image/png'])

        all_m = decoded['gemini-all']
        self.assertTrue(all_m['video/mp4'])
        self.assertTrue(all_m['video/quicktime'])
        self.assertFalse(all_m['video/x-msvideo'])
        self.assertTrue(all_m['application/pdf'])

        raw_b64 = base64.b64encode(b'arbitrary-video-bytes').decode('ascii')
        for mime in ('video/mp4', 'video/webm', 'video/quicktime', 'video/x-msvideo'):
            out = input_media.media_part({'inlineData': {'mimeType': mime, 'data': raw_b64}}, '/body/contents/0/parts/0', 'user')
            self.assertEqual(out, [{'mimeType': mime, 'inlineData': raw_b64}])
        with self.assertRaises(input_media.InputError):
            input_media.media_part({'inlineData': {'mimeType': 'video/mp4', 'data': ''}}, '/body/contents/0/parts/0', 'user')

    def test_gif_frames_preserve_colors_and_request_budget(self):
        """验证缺省原样、启用后首尾帧和同次请求总量。@return 无。"""
        from PIL import Image

        frames = [Image.new('RGB', (16, 16), (i * 20, 20, 220 - i * 20)) for i in range(9)]
        gif = io.BytesIO()
        frames[0].save(gif, format='GIF', save_all=True, append_images=frames[1:], duration=100, disposal=2)
        media = {'inlineData': {'mimeType': 'image/gif', 'data': base64.b64encode(gif.getvalue()).decode()}}
        user = {'role': 'user', 'parts': [media]}
        raw = {'schema_version': 1, 'type': 'gemini_request', 'request_id': 'gif-trial', 'model': 'gemini-synthetic',
               'body': {'contents': [user, user]}}
        output = gemini_contract.decode_request(raw, fixed_model=self.fixed_model)['native_steps']
        self.assertEqual(output[0]['userInput']['media'][0]['inlineData'], media['inlineData']['data'])
        raw['gif_frames'] = True
        output = gemini_contract.decode_request(raw, fixed_model=self.fixed_model)['native_steps']
        for step in output:
            images = step['userInput']['media']
            self.assertEqual([image['mimeType'] for image in images], ['image/png'] * 8)
            for index, original in ((0, frames[0]), (-1, frames[-1])):
                with Image.open(io.BytesIO(base64.b64decode(images[index]['inlineData']))) as frame:
                    self.assertEqual(frame.convert('RGB').getpixel((0, 0)), original.getpixel((0, 0)))
        raw['body']['contents'] = [user] * 17
        with self.assertRaisesRegex(InputError, 'gif_conversion_limit'):
            gemini_contract.decode_request(raw, fixed_model=self.fixed_model)

    def test_model_tool_placeholder_keeps_history_indices(self):
        """验证首次请求可转换带五个空占位的 293 条合成历史。@return 无。"""
        indices = (273, 275, 277, 281, 283)
        contents = [{'role': 'model' if i % 2 else 'user', 'parts': [{'text': str(i)}]} for i in range(293)]
        for i in indices:
            contents[i]['parts'] = [{}, {'functionCall': {'name': 'synthetic_tool', 'args': {'index': i}}}]
            contents[i + 1]['parts'] = [{'functionResponse': {'name': 'synthetic_tool', 'response': {'index': i}}}]
        raw = {'schema_version': 1, 'type': 'gemini_request', 'request_id': 'synthetic-history',
            'model': self.fixed_model[0], 'body': {'contents': contents}}
        original = copy.deepcopy(raw['body'])

        decoded = request(raw, fixed_model=self.fixed_model)

        self.assertEqual(raw['body'], original)
        self.assertEqual(decoded['gemini_body'], original)
        steps = decoded['native_steps']
        self.assertEqual(len(steps), len(contents))
        for i in indices:
            call, = steps[i]['plannerResponse']['toolCalls']
            self.assertEqual(call['id'], f'gemini-history-{i}-1')
            self.assertEqual(steps[i + 1]['metadata']['toolCall'], call)
            self.assertEqual(steps[i + 1]['generic']['result']['resultValue'],
                gemini_contract.native_value({'index': i}))

    def test_history_only_accepts_leading_empty_part_before_model_calls(self):
        """其他空 Part 和非法调用沿原索引拒绝。@return 无。"""
        call = {'functionCall': {'name': 'synthetic_tool'}}
        for role, parts, error in (
                ('user', [{}, call], 'invalid_gemini_part:/body/contents/0/parts/0'),
                ('model', [{}], 'invalid_gemini_part:/body/contents/0/parts/0'),
                ('model', [{}, {'text': '合成答复'}], 'invalid_gemini_part:/body/contents/0/parts/0'),
                ('model', [call, {}], 'invalid_gemini_part:/body/contents/0/parts/1'),
                ('model', [{}, call, {'text': '合成答复'}], 'invalid_gemini_part:/body/contents/0/parts/0'),
                ('model', [{'thought': False}, call], 'invalid_gemini_part:/body/contents/0/parts/0'),
                ('model', [None, call], 'invalid_gemini_object:/body/contents/0/parts/0'),
                ('model', [{}, {'functionCall': None}], 'invalid_gemini_object:/body/contents/0/parts/1/functionCall'),
        ):
            with self.subTest(role=role, parts=parts), self.assertRaisesRegex(InputError, error + '$'):
                gemini_contract.native_history([{'role': role, 'parts': parts}], native_model=self.fixed_model[1])

    def test_parallel_history_placeholder_and_numeric_result_aliases(self):
        """同名并行调用按组内顺序恢复旧式结果 ID，保留原正文与实际回填。@return 无。"""
        contents = [{'role': 'user', 'parts': [{'text': str(i)}]} for i in range(225)]
        alias_ids = ['call_200', 'call_100']
        calls = [{'functionCall': {'name': 'lookup', 'args': {'index': i}}} for i in range(2)]
        results = [{'functionResponse': {'name': alias, 'response': {'content': str(i), 'name': alias}}}
            for i, alias in enumerate(alias_ids)]
        contents.extend([{'role': 'model', 'parts': [{}, *calls]}, {'role': 'user', 'parts': results}])
        original = copy.deepcopy(contents)
        decoded = request({'schema_version': 1, 'type': 'gemini_request', 'request_id': 'parallel-history',
            'model': self.fixed_model[0], 'body': {'contents': contents}}, fixed_model=self.fixed_model)
        self.assertEqual(original, contents)
        self.assertEqual(decoded['gemini_body']['contents'], original)
        steps = decoded['native_steps']
        planned = steps[225]['plannerResponse']['toolCalls']
        self.assertEqual([call['id'] for call in planned], alias_ids)
        for i, step in enumerate(steps[226:]):
            self.assertEqual(step['metadata']['toolCall'], planned[i])
            self.assertEqual(step['generic']['args'], {'index': str(i)})
            self.assertEqual(step['generic']['result']['resultValue'],
                gemini_contract.native_value(results[i]['functionResponse']['response']))
        self.assertEqual(len(steps), 228)

        for field, value in (('other_name', 'other_lookup'), ('duplicate', alias_ids[0]),
                ('undeclared_format', 'unknown'), ('explicit_id', 'known-call'), ('declared', alias_ids[1])):
            broken = copy.deepcopy(contents[-2:])
            names = []
            if field == 'other_name':
                broken[0]['parts'][2]['functionCall']['name'] = value
            elif field == 'explicit_id':
                broken[0]['parts'][2]['functionCall']['id'] = value
            elif field == 'declared':
                names = [value]
            else:
                broken[1]['parts'][1]['functionResponse']['name'] = value
            with self.subTest(field=field), self.assertRaisesRegex(InputError, 'function_response'):
                gemini_contract.native_history(broken, names, native_model=self.fixed_model[1])

    def test_legacy_letter_ids_require_prior_history_evidence(self):
        """已观测旧式编号可恢复，普通纯字母名称单独出现时仍拒绝。@return 无。"""
        call = {'role': 'model', 'parts': [{'functionCall': {'name': 'synthetic_lookup', 'args': {}}}]}
        ids = ['V7rd5Z9q', 'QvKrmPax', 'call_' + 'a1f0' * 8]
        replies = [{'role': 'user', 'parts': [{'functionResponse': {'name': alias, 'response': {}}}]} for alias in ids]
        turns = [turn for reply in replies for turn in (call, reply)]
        steps = gemini_contract.native_history(turns, native_model=self.fixed_model[1])
        self.assertEqual([step['metadata']['toolCall']['id'] for step in steps if 'generic' in step], ids)
        with self.assertRaisesRegex(InputError, 'ambiguous_or_unknown_function_response'):
            gemini_contract.native_history(turns[2:4], native_model=self.fixed_model[1])

    def test_legacy_tool_history_reconstructs_unambiguous_calls_and_keeps_input(self):
        """旧格式按相邻单轮恢复，多个或冲突的历史给出拒绝。@return 无。"""
        call = {'functionCall': {'name': 'synthetic_tool', 'args': {'value': 1}}}
        reply = {'functionResponse': {'name': 'call_123', 'response': {'success': True}}}
        contents = [{'role': 'model', 'parts': [{}, call]}, {'role': 'user', 'parts': [reply]}]
        original = copy.deepcopy(contents)
        steps = gemini_contract.native_history(contents, native_model=self.fixed_model[1])
        self.assertEqual(contents, original)
        original_call = steps[0]['plannerResponse']['toolCalls'][0]
        self.assertEqual(original_call['id'], 'call_123')
        self.assertEqual(original_call['name'], 'synthetic_tool')
        self.assertEqual(steps[1]['metadata']['toolCall'], original_call)
        for invalid in (contents * 2, [{**contents[0], 'parts': [call, call]}, contents[1]],
                [contents[0], {'role': 'user', 'parts': [{'text': '间隔'}]}, contents[1]]):
            with self.assertRaisesRegex(InputError, 'function_response'):
                gemini_contract.native_history(invalid, native_model=self.fixed_model[1])
        with self.assertRaisesRegex(InputError, 'ambiguous_or_unknown_function_response'):
            gemini_contract.native_history(contents, ['call_123'], native_model=self.fixed_model[1])

    def test_closed_tool_batch_allows_a_new_question_and_preserves_the_caller_body(self):
        """旧工具记录作为上下文导入，新问题及随后回填仍使用原始正文。@return 无。"""
        later = [{'role': 'model', 'parts': [{'text': '上一轮已结束'}]},
            {'role': 'user', 'parts': [{'text': '新的问题'}]}]
        for names, aliases in [(['Read'], ['abcdefgh']), (['Read', 'List', 'Read'], ['call_3', 'call_1', 'call_2'])]:
            with self.subTest(names=names):
                calls = [{'functionCall': {'name': name, 'args': {'index': i}}} for i, name in enumerate(names)]
                results = [{'functionResponse': {'name': alias, 'response': {'value': alias}}} for alias in aliases]
                model = {'role': 'model', 'parts': [calls[0], {'text': '调用说明'}, *calls[1:]]}
                users = [{'role': 'user', 'parts': [part]} for part in results]
                users[-1]['parts'].append({'text': '工具附言'})
                body = {'contents': [model, *users, *later]}
                original = copy.deepcopy(body)
                decoded = request({'schema_version': 1, 'type': 'gemini_request', 'request_id': 'history',
                    'model': self.fixed_model[0], 'body': body}, fixed_model=self.fixed_model)
                self.assertEqual(original, body)
                self.assertEqual(original, decoded['gemini_body'])
                steps = decoded['native_steps']
                self.assertEqual(steps[-1]['userInput']['userResponse'], '新的问题')
                if len(names) == 1:
                    self.assertEqual(steps[0]['plannerResponse']['toolCalls'], [steps[1]['metadata']['toolCall']])
                    self.assertEqual(steps[1]['generic']['result']['resultValue'],
                        gemini_contract.native_value(results[0]['functionResponse']['response']))
                else:
                    plan = steps[0]['plannerResponse']
                    self.assertNotIn('toolCalls', plan)
                    self.assertFalse(any('generic' in step for step in steps))
                    lines = plan['response'].splitlines()
                    self.assertEqual(lines[1], '调用说明')
                    self.assertEqual([json.loads(line[line.index('{'):]) for line in (lines[0], *lines[2:])], calls)
                    for i, part in enumerate(results):
                        lines = steps[i + 1]['userInput']['userResponse'].splitlines()
                        self.assertEqual(json.loads(lines[0][lines[0].index('{'):]), part)
                    self.assertEqual(lines[1:], ['工具附言'])
                active = {'name': 'Read', 'args': {}, 'id': 'current'}
                incoming = {'contents': [*original['contents'], {'role': 'model', 'parts': [{'functionCall': active}]},
                    {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'id': 'current', 'response': {'ok': True}}}]}]}
                self.assertEqual(gemini_contract.continuation_results(original, [active], incoming), [{'ok': True}])
                incoming['contents'][-1]['parts'][0]['functionResponse']['id'] = 'wrong'
                with self.assertRaisesRegex(InputError, 'gemini_pending_results_mismatch'):
                    gemini_contract.continuation_results(original, [active], incoming)
                with self.assertRaisesRegex(InputError, 'ambiguous_or_unknown_function_response'):
                    gemini_contract.native_history([model, *users], native_model=self.fixed_model[1])

    def test_closed_conflicting_ids_stay_in_the_transcript_and_leave_the_live_id_available(self):
        """旧记录的冲突编号作为历史数据保留，当轮只绑定实际回填。@return 无。"""
        calls = [{'functionCall': {'name': name, 'id': 'reused'}} for name in ('Read', 'List')]
        replies = [{'functionResponse': {'name': name, 'id': 'reused', 'response': {}}} for name in ('List', 'Read')]
        rows = [{'role': 'model', 'parts': calls}, {'role': 'user', 'parts': replies},
            {'role': 'model', 'parts': calls[:1]}, {'role': 'user', 'parts': replies[1:]}]
        steps = gemini_contract.native_history(rows, native_model=self.fixed_model[1])
        self.assertNotIn('toolCalls', steps[0]['plannerResponse'])
        self.assertEqual(steps[-1]['metadata']['toolCall']['id'], 'reused')
        replies[0]['functionResponse']['response'] = None
        with self.assertRaisesRegex(InputError, 'invalid_function_response'):
            gemini_contract.native_history(rows, native_model=self.fixed_model[1])

    def test_mixed_tool_history_pairs_results_across_user_contents(self):
        """历史和实时回填按工具名补齐，并保留稍后收到的显式 ID。@return 无。"""
        names = ('synthetic_lookup', 'synthetic_tool', 'synthetic_tool', 'synthetic_tool')
        calls = [{'name': name, 'id': f'call-{index}', 'args': {'index': index}}
            for index, name in enumerate(names)]
        previous = {'contents': [{'role': 'user', 'parts': [{'text': '合成问题'}]}]}
        expected = [{'value': index} for index in range(len(calls))]
        for sequence, with_id in (((1, 2, 3, 0), False), ((2, 1, 3, 0), True)):
            with self.subTest(with_id=with_id):
                model_parts = [{'functionCall': {'name': call['name'], 'args': copy.deepcopy(call['args'])}}
                    for call in calls]
                replies = [{'functionResponse': {'name': names[index], 'response': copy.deepcopy(expected[index])}}
                    for index in sequence]
                if with_id:
                    model_parts[1]['functionCall']['id'] = calls[1]['id']
                    replies[1]['functionResponse']['id'] = calls[1]['id']
                model = {'role': 'model', 'parts': model_parts}
                contents = [*previous['contents'], model, {'role': 'user', 'parts': replies}]
                original = copy.deepcopy(contents)
                self.assertEqual(gemini_contract.continuation_results(previous, calls, {'contents': contents}), expected)
                history = [*contents[:-1], {'role': 'user', 'parts': replies[:1]},
                    {'role': 'user', 'parts': replies[1:]}]
                steps = gemini_contract.native_history(history, native_model=self.fixed_model[1])
                generic = [step['generic'] for step in steps if 'generic' in step]
                self.assertEqual([step['args']['index'] for step in generic], ['0', '1', '2', '3'])
                self.assertEqual([step['result']['resultValue'] for step in generic],
                    [gemini_contract.native_value(value) for value in expected])
                self.assertEqual(contents, original)

    def test_gemini_history_normalizes_thought_signature_encoding(self):
        """工具和思考签名兼容双字母表与缺省填充，原字节保持一致。@return 无。"""
        for signature in ('+/8=', '+/8', '-_8=', '-_8'):
            with self.subTest(signature=signature):
                turns = [
                    {'role': 'model', 'parts': [
                        {'text': '合成思考', 'thought': True, 'thoughtSignature': signature},
                        {'functionCall': {'name': 'synthetic_tool', 'id': 'synthetic-id'}, 'thoughtSignature': signature},
                    ]},
                    {'role': 'user', 'parts': [{'functionResponse': {
                        'name': 'synthetic_tool', 'id': 'synthetic-id', 'response': {'ok': True},
                    }}]},
                ]
                original = copy.deepcopy(turns)
                plan, reply = gemini_contract.native_history(turns, native_model=self.fixed_model[1])
                planner = plan['plannerResponse']
                self.assertEqual(planner['thinkingSignature'], '+/8=')
                self.assertEqual(planner['toolCalls'][0]['thinkingSignature'], '+/8=')
                self.assertEqual(reply['metadata']['toolCall']['thinkingSignature'], '+/8=')
                self.assertEqual(turns, original)
        for malformed in ('', '-+8=', '-_8==', 'A', 'bad%'):
            with self.subTest(malformed=malformed), self.assertRaisesRegex(InputError, 'invalid_gemini_thought_signature'):
                gemini_contract.call_signature(malformed, {})

    def test_tool_continuation_checks_history_arguments_and_explicit_ids(self):
        """工具续轮保持原历史和真实调用归属，拒绝改写与错ID。@return 无。"""
        previous = {'contents': [
            {'role': 'user', 'parts': [{'text': '合成问题'}]},
            {'role': 'model', 'parts': [{}, {'functionCall': {'name': 'synthetic_tool', 'id': 'earlier-call'}}]},
            {'role': 'user', 'parts': [{'functionResponse': {'name': 'synthetic_tool', 'id': 'earlier-call', 'response': {}}}]},
        ]}
        call = {'name': 'synthetic_tool', 'args': {'value': 1}, 'id': 'synthetic-call'}
        incoming = copy.deepcopy(previous)
        incoming['contents'] += [{'role': 'model', 'parts': [{}, {'functionCall': copy.deepcopy(call)}]},
            {'role': 'user', 'parts': [{'functionResponse': {'name': 'synthetic_tool', 'id': 'synthetic-call',
                'response': {'value': '合成结果'}}}]}]
        self.assertEqual(gemini_contract.continuation_results(previous, [call], incoming),
            [{'value': '合成结果'}])
        continuation = copy.deepcopy(incoming)
        continuation['contents'].append({'role':'user','parts':[{'text':'收到结果后继续'}]})
        self.assertEqual(gemini_contract.continuation_results(previous, [call], continuation),
            [{'value':'合成结果'}])
        raw = {'schema_version': 1, 'type': 'gemini_request', 'request_id': 'synthetic-continuation',
            'model': self.fixed_model[0], 'body': continuation}
        decoded = request(raw, fixed_model=self.fixed_model)
        self.assertEqual(decoded['gemini_body'], continuation)
        steps = decoded['native_steps']
        self.assertEqual(steps[-2]['type'], 'CORTEX_STEP_TYPE_GENERIC')
        self.assertEqual(steps[-2]['metadata']['toolCall']['id'], 'synthetic-call')
        self.assertEqual(steps[-1]['userInput']['userResponse'], '收到结果后继续')
        rewritten = copy.deepcopy(incoming)
        rewritten['contents'][1]['parts'].pop(0)
        with self.assertRaisesRegex(InputError, 'gemini_pending_history_mismatch'):
            gemini_contract.continuation_results(previous, [call], rewritten)
        rewritten = copy.deepcopy(incoming)
        rewritten['contents'][-2]['parts'][1]['functionCall']['args']['value'] = 2
        with self.assertRaisesRegex(InputError, 'gemini_pending_call_mismatch'):
            gemini_contract.continuation_results(previous, [call], rewritten)
        incoming['contents'][-1]['parts'][0]['functionResponse']['name'] = 'old-result-name'
        self.assertEqual(gemini_contract.continuation_results(previous, [call], incoming),
            [{'value': '合成结果'}])
        result = incoming['contents'][-1]['parts'][0]['functionResponse']
        result.pop('id')
        result['name'] = 'synthetic-call'
        self.assertEqual(gemini_contract.continuation_results(previous, [call], incoming),
            [{'value': '合成结果'}])
        incoming['contents'][-1]['parts'][0]['functionResponse']['id'] = 'wrong-call'
        with self.assertRaises(InputError):
            gemini_contract.continuation_results(previous, [call], incoming)
        incoming['contents'][0]['parts'][0]['text'] = '改写后的历史'
        with self.assertRaises(InputError):
            gemini_contract.continuation_results(previous, [call], incoming)

    def test_parallel_same_name_gemini_results_keep_original_call_order(self):
        """双 Read 的 ID 被中转移除后，历史和活跃工具轮仍按原参数绑定。@return 无。"""
        calls = [{'name': 'Read', 'id': f'call-{i}', 'args': {'path': f'{i}.txt'}} for i in range(2)]
        previous = {'contents': [{'role': 'user', 'parts': [{'text': '读取两个文件'}]}]}
        model = {'role': 'model', 'parts': [{'functionCall': {'name': call['name'], 'args': call['args']}}
            for call in calls]}
        values = [{'content': '文件甲'}, {'content': '文件乙'}]
        results = {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': value}}
            for value in values]}
        incoming = {'contents': [*previous['contents'], model, results]}
        self.assertEqual(gemini_contract.continuation_results(previous, calls, incoming), values)
        generic = [step for step in gemini_contract.native_history(incoming['contents'], native_model=self.fixed_model[1]) if 'generic' in step]
        self.assertEqual([step['generic']['args']['path'] for step in generic], ['0.txt', '1.txt'])
        self.assertEqual([step['generic']['result']['resultValue'] for step in generic],
            [gemini_contract.native_value(value) for value in values])

        for index, part in enumerate(results['parts']):
            part['functionResponse']['id'] = calls[index]['id']
            model['parts'][index]['functionCall']['id'] = calls[index]['id']
        results['parts'].reverse()
        self.assertEqual(gemini_contract.continuation_results(previous, calls, incoming), values)
        results['parts'][0]['functionResponse']['id'] = calls[0]['id']
        with self.assertRaisesRegex(InputError, 'gemini_pending_results_mismatch'):
            gemini_contract.continuation_results(previous, calls, incoming)

    def test_tool_config_mode_accepts_validated_and_any_with_allowed_names(self):
        """核对 Gemini functionCallingConfig.mode 放行 AUTO/MODE_UNSPECIFIED/VALIDATED/ANY 与 allowedFunctionNames，NONE 置空工具，未知枚举继续拒绝。@return 无。"""
        base = {'schema_version': 1, 'type': 'gemini_request', 'request_id': 'req-mode',
                'model': self.fixed_model[0],
                'body': {'contents': [{'role': 'user', 'parts': [{'text': '你好'}]}],
                         'tools': [{'functionDeclarations': [
                             {'name': 'ping', 'description': 'ping',
                              'parameters': {'type': 'OBJECT', 'properties': {}}},
                             {'name': 'pong', 'description': 'pong',
                              'parameters': None},
                         ]}]}}
        for mode in ('AUTO', 'MODE_UNSPECIFIED', 'VALIDATED', 'ANY'):
            raw = copy.deepcopy(base)
            raw['body']['toolConfig'] = {'functionCallingConfig': {'mode': mode}}
            decoded = gemini_contract.decode_request(raw, fixed_model=self.fixed_model)
            self.assertEqual([t['name'] for t in decoded['tools']], ['ping', 'pong'], mode)
            if mode == 'ANY':
                self.assertIn({'field': 'toolConfig.functionCallingConfig.mode', 'policy': 'downgraded_any_to_auto'},
                              decoded['compatibility_notes'])
        raw_filtered = copy.deepcopy(base)
        raw_filtered['body']['toolConfig'] = {'functionCallingConfig': {'mode': 'ANY', 'allowedFunctionNames': ['pong']}}
        decoded_filtered = gemini_contract.decode_request(raw_filtered, fixed_model=self.fixed_model)
        self.assertEqual([t['name'] for t in decoded_filtered['tools']], ['pong'])
        self.assertEqual(decoded_filtered['tools'][0]['input_schema'], {'type': 'object', 'properties': {}})
        raw_bad_allowed = copy.deepcopy(base)
        raw_bad_allowed['body']['toolConfig'] = {'functionCallingConfig': {'mode': 'ANY', 'allowedFunctionNames': ['missing']}}
        with self.assertRaisesRegex(InputError, 'unsupported_gemini_tool_mode'):
            gemini_contract.decode_request(raw_bad_allowed, fixed_model=self.fixed_model)
        raw_none = copy.deepcopy(base)
        raw_none['body']['toolConfig'] = {'functionCallingConfig': {'mode': 'NONE'}}
        self.assertEqual(gemini_contract.decode_request(raw_none, fixed_model=self.fixed_model)['tools'], [])
        raw_unknown = copy.deepcopy(base)
        raw_unknown['body']['toolConfig'] = {'functionCallingConfig': {'mode': 'UNKNOWN_MODE'}}
        with self.assertRaisesRegex(InputError, 'unsupported_gemini_tool_mode'):
            gemini_contract.decode_request(raw_unknown, fixed_model=self.fixed_model)

    def test_definitions_normalizes_null_parameters_and_ignores_builtin_tools(self):
        """核对 parameters/parametersJsonSchema=null 归一化与服务端内置工具白名单忽略，拒绝非法值与未知工具键。@return 无。"""
        raw = {'schema_version': 1, 'type': 'gemini_request', 'request_id': 'req-builtins',
               'model': self.fixed_model[0],
               'body': {'contents': [{'role': 'user', 'parts': [{'text': '你好'}]}],
                        'tools': [
                            {'googleSearch': {}},
                            {'urlContext': {}, 'codeExecution': {}, 'functionDeclarations': [
                                {'name': 'no_params', 'description': 'd', 'parameters': None},
                                {'name': 'no_json_schema', 'description': 'd', 'parametersJsonSchema': None},
                            ]},
                            {'google_search': {}, 'googleSearchRetrieval': {}, 'url_context': {}, 'code_execution': {}},
                        ]}}
        decoded = gemini_contract.decode_request(raw, fixed_model=self.fixed_model)
        self.assertEqual([t['name'] for t in decoded['tools']], ['no_params', 'no_json_schema'])
        for item in decoded['tools']:
            self.assertEqual(item['input_schema'], {'type': 'object', 'properties': {}})
        ignored = {note['field'] for note in decoded['compatibility_notes'] if note.get('policy') == 'ignored_builtin_tool'}
        self.assertEqual(ignored, {
            'tools.googleSearch', 'tools.google_search', 'tools.googleSearchRetrieval',
            'tools.urlContext', 'tools.url_context', 'tools.codeExecution', 'tools.code_execution',
        })
        bad_value = copy.deepcopy(raw)
        bad_value['body']['tools'] = [{'googleSearch': True}]
        with self.assertRaisesRegex(InputError, 'invalid_gemini_object'):
            gemini_contract.decode_request(bad_value, fixed_model=self.fixed_model)
        unknown_tool = copy.deepcopy(raw)
        unknown_tool['body']['tools'] = [{'unknownServerTool': {}}]
        with self.assertRaisesRegex(InputError, 'unsupported_gemini_field'):
            gemini_contract.decode_request(unknown_tool, fixed_model=self.fixed_model)


if __name__ == '__main__':
    unittest.main()
