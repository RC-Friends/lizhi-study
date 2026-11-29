import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import serve_gs1


class ServeGs1UnitTests(unittest.TestCase):
    def test_choice_and_score_confidence_formulas(self):
        # 均匀四选一置信度为 0，满概率为 1，0.7 对应 (0.7 - 0.25) / 0.75 = 0.6
        self.assertAlmostEqual(serve_gs1.choice_confidence([0.25, 0.25, 0.25, 0.25]), 0.0)
        self.assertAlmostEqual(serve_gs1.choice_confidence([1.0, 0.0, 0.0, 0.0]), 1.0)
        self.assertAlmostEqual(serve_gs1.choice_confidence([0.1, 0.1, 0.1, 0.7]), 0.6)
        self.assertEqual(serve_gs1.choice_confidence([1.0]), 1.0)
        self.assertAlmostEqual(serve_gs1.score_confidence([0.0, 0.0, 1.0]), 1.0)

    def test_build_answer_normalizes_and_matches_schema(self):
        question = {'type': 'choice', 'instructions': '选择最佳项', 'criteria': {'A': '一', 'B': '二', 'C': '三', 'D': '四'}}
        answer = serve_gs1.build_answer(question, [1.0, 1.0, 1.0, 7.0])
        self.assertEqual(answer['type'], 'choice')
        self.assertEqual(answer['choice'], 'D')
        self.assertAlmostEqual(sum(answer['probabilities'].values()), 1.0)
        self.assertAlmostEqual(answer['confidence'], 0.6)

        noul = serve_gs1.build_answer({'type': 'noul', 'instructions': '是否成立'}, [0.2, 0.8])
        self.assertEqual(noul, {'type': 'noul', 'noul': 0.8})

        score = serve_gs1.build_answer({'type': 'score', 'instructions': '评分', 'criteria': ['差', '中', '好']}, [0.0, 0.5, 0.5])
        self.assertEqual(score['type'], 'score')
        self.assertAlmostEqual(score['score'], 1.5)
        self.assertEqual(score['legend'], {'0': '差', '1': '中', '2': '好'})

    def test_validate_systemone_request_text_and_multimodal(self):
        text_req = {
            'model': 'bigai/GS1-4B',
            'state': {'question': '1+1=?'},
            'questions': {'answer': {'type': 'choice', 'instructions': '选出答案', 'criteria': {'A': '1', 'B': '2'}}},
        }
        _, visual = serve_gs1.validate_systemone_request(text_req)
        self.assertFalse(visual)

        mm_req = {
            **text_req,
            'state': [
                {'type': 'text', 'text': '看图答题'},
                {'type': 'image', 'image': 'data:image/png;base64,iVBORw0KGgo='},
            ],
        }
        _, visual = serve_gs1.validate_systemone_request(mm_req)
        self.assertTrue(visual)

        # 拒绝三键图片对象或外链 URL，严格遵循 BIGAI GS1 模板契约
        for bad_image in [
            {'type': 'image', 'image': 'data:image/png;base64,abc', 'extra': True},
            {'type': 'image', 'image': 'https://example.org/a.png'},
        ]:
            with self.assertRaises(serve_gs1.RequestValidationError):
                serve_gs1.validate_systemone_request({**text_req, 'state': [bad_image]})

        with self.assertRaises(serve_gs1.RequestValidationError):
            serve_gs1.validate_systemone_request({**text_req, 'questions': {}})

    def test_infer_lora_rank(self):
        class FakeTensor:
            def __init__(self, shape):
                self.shape = shape

        self.assertEqual(serve_gs1.infer_lora_rank({'layers.0.q_proj.lora_A': FakeTensor((16, 2048))}), 16)
        self.assertEqual(serve_gs1.infer_lora_rank({'decision_head.weight': FakeTensor((4, 2048))}, fallback_rank=8), 8)


class ServeGs1HttpTests(unittest.TestCase):
    def _start_server(self, *, api_key='', vision_enabled=True, strict_model_name=False):
        def fake_decide(payload, visual):
            if visual and not vision_enabled:
                raise serve_gs1.RequestValidationError('未启用视觉输入', status=400, code='vision_disabled')
            answers = {
                qid: serve_gs1.build_answer(q, [0.05, 0.05, 0.1, 0.8] if q['type'] == 'choice' and len(q['criteria']) == 4 else [0.85, 0.15])
                for qid, q in payload['questions'].items()
            }
            return {'model': 'bigai/GS1-4B', 'answers': answers, 'usage': {'input_tokens': 42, 'output_tokens': len(answers)}}

        server = serve_gs1.SystemOneHTTPServer(
            ('127.0.0.1', 0),
            served_model_name='bigai/GS1-4B',
            decide_fn=fake_decide,
            api_key=api_key,
            vision_enabled=vision_enabled,
            device_label='cpu',
            strict_model_name=strict_model_name,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=3)))
        return f'http://127.0.0.1:{server.server_address[1]}'

    def _request(self, url, *, body=None, headers=None):
        data = None if body is None else json.dumps(body).encode('utf-8')
        req_headers = {'Content-Type': 'application/json'} if data is not None else {}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, data=data, headers=req_headers, method='POST' if data is not None else 'GET')
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode('utf-8'))

    def test_no_auth_health_models_and_systemone_endpoints(self):
        base = self._start_server(api_key='', vision_enabled=True)
        status, health = self._request(f'{base}/health')
        self.assertEqual(status, 200)
        self.assertEqual(health['ok'], True)
        self.assertEqual(health['model'], 'bigai/GS1-4B')
        self.assertEqual(health['auth_required'], False)

        status, models = self._request(f'{base}/v1/models')
        self.assertEqual(status, 200)
        self.assertEqual(models['data'][0]['id'], 'bigai/GS1-4B')

        payload = {
            'model': 'bigai/GS1-4B',
            'state': {'module': '数量关系', 'question': '每本 12 元，两本共几元？', 'options': {'A': '12', 'B': '18', 'C': '20', 'D': '24'}},
            'questions': {'answer': {'type': 'choice', 'instructions': '选择唯一正确答案', 'criteria': {'A': '12', 'B': '18', 'C': '20', 'D': '24'}}},
        }
        status, result = self._request(f'{base}/v1/systemone', body=payload)
        self.assertEqual(status, 200)
        self.assertEqual(result['model'], 'bigai/GS1-4B')
        self.assertEqual(result['answers']['answer']['choice'], 'D')
        self.assertAlmostEqual(sum(result['answers']['answer']['probabilities'].values()), 1.0)
        self.assertEqual(result['usage'], {'input_tokens': 42, 'output_tokens': 1})

    def test_bearer_auth_strict_model_and_vision_disabled(self):
        base = self._start_server(api_key='local-test-secret', vision_enabled=False, strict_model_name=True)
        payload = {
            'model': 'bigai/GS1-4B',
            'state': [{'type': 'text', 'text': '看图'}, {'type': 'image', 'image': 'data:image/png;base64,iVBORw0KGgo='}],
            'questions': {'answer': {'type': 'choice', 'instructions': '选择', 'criteria': {'A': '1', 'B': '2'}}},
        }
        status, _ = self._request(f'{base}/v1/systemone', body=payload)
        self.assertEqual(status, 401)

        status, _ = self._request(f'{base}/v1/systemone', body=payload, headers={'Authorization': 'Bearer wrong'})
        self.assertEqual(status, 401)

        auth = {'Authorization': 'Bearer local-test-secret'}
        status, err = self._request(f'{base}/v1/systemone', body={**payload, 'model': 'other-model'}, headers=auth)
        self.assertEqual(status, 404)
        self.assertEqual(err['error']['code'], 'model_not_found')

        status, err = self._request(f'{base}/v1/systemone', body=payload, headers=auth)
        self.assertEqual(status, 400)
        self.assertEqual(err['error']['code'], 'vision_disabled')

        status, ok = self._request(f'{base}/v1/systemone', body={**payload, 'state': '纯文字'}, headers=auth)
        self.assertEqual(status, 200)
        self.assertEqual(ok['answers']['answer']['choice'], 'A')


if __name__ == '__main__':
    unittest.main()
