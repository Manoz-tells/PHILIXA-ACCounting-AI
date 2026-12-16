import json,unittest
from types import SimpleNamespace
from unittest.mock import patch
from app.services.routing import intent_router_model as model
from app.services.routing.intent_router import RouteDecision


class ModelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.settings=SimpleNamespace(ai_api_key='synthetic-not-a-key',groq_api_key=None,ai_economy_model='openai/gpt-oss-20b')
        self.patches=[patch.object(model,'ready',return_value=True),patch.object(model,'get_settings',return_value=self.settings),
            patch.object(model,'GroqProvider',return_value=SimpleNamespace(base_url='https://api.groq.com/openai/v1/chat/completions')),
            patch.object(model.groq_gateway,'enabled',return_value=True)]
        for p in self.patches:p.start()

    async def asyncTearDown(self):
        for p in self.patches:p.stop()

    def response(self,value,finish='stop'):
        return {'choices':[{'finish_reason':finish,'message':{'content':json.dumps(value)}}],'usage':{'total_tokens':100}}

    async def test_existing_bill_action_continues_exact_draft_not_field_read(self):
        from app.services.routing.intent_router import first_step,validate_evidence
        context={'task_id':'a'*32,'draft_id':'b'*32,'can_continue':True,'attachment_document_ids':['c'*32],
                 'attachment_index':[{'drafts':[{'id':'b'*32,'revision':0}]}]}
        for text in ('Is invoice ko Tally entry ke liye prepare karo','Please post this uploaded purchase','is bill ki entry karo'):
            wire=model.WireRoute(intent='bill_processing',context_relation='continue_current',document_draft_id='b'*32)
            with patch.object(model,'_post_json',return_value=self.response(wire.model_dump())) as post:
                decision,_=await model.classify(text,context,'d'*32)
            self.assertEqual(decision.handler,'domain_continuation');self.assertEqual(decision.target_task_id,'a'*32)
            self.assertEqual(first_step(decision,context)['tool'],'purchase_context');post.assert_called_once()
        context['attachment_index'][0]['drafts'].append({'id':'e'*32})
        ambiguous=model.resolve(model.WireRoute(intent='bill_processing',context_relation='continue_current'),context)
        self.assertEqual(ambiguous.handler,'clarify')
        foreign=model.resolve(model.WireRoute(intent='bill_processing',context_relation='continue_current',document_draft_id='f'*32),context)
        self.assertEqual(foreign.handler,'clarify')
        with self.assertRaises(ValueError):model.resolve(model.WireRoute(intent='help',context_relation='continue_current',conversational_reply='Help'),context)
        # Model returning purchase with continue_current for an active draft resolves seamlessly to bill_processing continuation
        single_context={'task_id':'a'*32,'draft_id':'b'*32,'can_continue':True,'attachment_index':[{'drafts':[{'id':'b'*32,'revision':0}]}]}
        purch_continue=model.resolve(model.WireRoute(intent='purchase',context_relation='continue_current'),single_context)
        self.assertEqual(purch_continue.intent,'bill_processing')
        self.assertEqual(purch_continue.handler,'domain_continuation')
        self.assertEqual(purch_continue.target_draft_id,'b'*32)

    async def test_one_shared_gateway_attempt(self):
        decision=model.WireRoute(intent='help',conversational_reply='I can help with supported tasks.')
        with patch.object(model,'_post_json',return_value=self.response(decision.model_dump())) as post:
            result,usage=await model.classify('How could you help?',{},'a'*32)
        post.assert_called_once();self.assertEqual(post.call_args.kwargs['max_attempts'],1)
        self.assertEqual(post.call_args.kwargs['timeout_seconds'],7);self.assertEqual(result.handler,'direct_reply')

    async def test_supplier_data_contract_classifies_without_an_extra_call(self):
        cases=[('What did we buy from Vendor A?', 'Vendor A', 'purchases', None, 'purchase_history_read'),
               ('Vendor B ka ledger balance dikhao', 'Vendor B', 'profile', None, 'supplier_read'),
               ('हमारे सभी सप्लायर दिखाओ', None, 'list', None, 'supplier_read'),
               ('mai kisee maal kharid ta hu or kon se stock kharid ta hu kis se', None, 'purchases', None, 'purchase_history_read'),
               ('हम किस पार्टी से क्या सामान लेते हैं', None, 'purchases', None, 'purchase_history_read'),
               ('Cement hum kis kis se kharidte hain?', None, 'purchases', 'Cement', 'purchase_history_read'),
               ('TimeNet se kaunsa maal liya hai?', 'TimeNet', 'purchases', None, 'purchase_history_read')]
        for message,party,data,item,expected in cases:
            with self.subTest(message=message,data=data,item=item):
                wire=model.WireRoute(intent='supplier_query',party_name=party,item_name=item,
                    supplier_question={'data':data,'quote':message},context_relation='continue_current')
                with patch.object(model,'_post_json',return_value=self.response(wire.model_dump())) as post:
                    decision,_=await model.classify(message,{'task_id':'a'*32},'b'*32)
                self.assertEqual(decision.intent,expected)
                self.assertEqual(decision.handler,'domain_read')
                self.assertEqual(decision.party_name,party)
                self.assertEqual(decision.item_name,item)
                self.assertIsNone(decision.target_task_id)
                self.assertFalse(decision.explicit_fields)
                post.assert_called_once()

    async def test_supplier_wire_requires_grounded_question_and_current_target(self):
        variants=[
            (model.WireRoute(intent='supplier_query',party_name='Vendor'), 'supplier_data_missing'),
            (model.WireRoute(intent='supplier_query',party_name='Vendor',
                supplier_question={'data':'purchases','quote':'not in message'}), 'supplier_question_ungrounded'),
            (model.WireRoute(intent='purchase_history_read',party_name='Vendor'), 'legacy_supplier_wire_route'),
            (model.WireRoute(intent='supplier_read',party_name='Vendor'), 'legacy_supplier_wire_route'),
            (model.WireRoute(intent='help',supplier_question={'data':'list','quote':'Vendor'},
                conversational_reply='Help'), 'unexpected_supplier_data')]
        for wire,reason in variants:
            with self.subTest(reason=reason):
                with patch.object(model,'_post_json',return_value=self.response(wire.model_dump())) as post:
                    with self.assertRaises(model.RoutingOutputError) as error:
                        await model.classify('Vendor se kya kharida?',{},'a'*32)
                self.assertEqual(error.exception.diagnostic[0]['type'],reason)
                post.assert_called_once()
        for party,data in [(None,'profile'),('Vendor','list')]:
            result=model.resolve(model.WireRoute(intent='supplier_query',party_name=party,
                supplier_question={'data':data,'quote':'Vendor'}),{})
            self.assertEqual(result.handler,'clarify')
        all_purchases=model.resolve(model.WireRoute(intent='supplier_query',party_name=None,
            supplier_question={'data':'purchases','quote':'Vendor'}),{})
        self.assertEqual(all_purchases.intent,'purchase_history_read')
        self.assertEqual(all_purchases.handler,'domain_read')

    async def test_conversation_reply_comes_from_same_call_and_stays_out_of_domain(self):
        cases=[('tera naam kya hai','Mera naam Philixa hai.'),
               ('How are you different from a person?', 'I am an AI assistant, not a person.'),
               ('Shukriya, bye','Shukriya! Phir milte hain.')]
        for message,answer in cases:
            wire=model.WireRoute(intent='smalltalk',conversational_reply=answer)
            with patch.object(model,'_post_json',return_value=self.response(wire.model_dump())) as post:
                decision,_=await model.classify(message,{},'a'*32)
            self.assertEqual(decision.conversational_reply,answer)
            self.assertIsNone(decision.target_task_id)
            post.assert_called_once()
        with self.assertRaises(ValueError):
            model.resolve(model.WireRoute(intent='smalltalk'),{})
        # Domain replies are stripped by resolve, rather than used as stock facts.
        # The source read remains mandatory even when the router emits stray prose.
        stock=model.resolve(model.WireRoute(intent='stock_read',item_name='*',conversational_reply='Stock 50'),{})
        self.assertIsNone(stock.conversational_reply)
        self.assertEqual(stock.handler,'domain_read')
        self.assertIsNone(stock.target_task_id)

    async def test_identity_reply_is_not_bound_to_supplier_or_task(self):
        context={'task_id':'a'*32,'can_continue':True,'choices':['Synthetic Supplier']}
        wire=model.WireRoute(intent='smalltalk',context_relation='switch_topic',
            conversational_reply="I do not know your name yet. What should I call you?")
        with patch.object(model,'_post_json',return_value=self.response(wire.model_dump())) as post:
            result,_=await model.classify('Do you know who I am?',context,'b'*32)
        self.assertEqual(result.intent,'smalltalk')
        self.assertIsNone(result.target_task_id)
        self.assertEqual(result.conversational_reply,wire.conversational_reply)
        post.assert_called_once()

    async def test_capability_manifest_is_server_supplied_and_matches_registry(self):
        import ast
        from pathlib import Path
        from app.services.routing.assistant_capabilities import SUPPORTED_TOOL_NAMES
        tree=ast.parse(Path('app/services/agent/task_agent_tools.py').read_text(encoding='utf-8'))
        actual={n.args[0].value for n in ast.walk(tree) if isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id=='Tool' and n.args and isinstance(n.args[0],ast.Constant)}
        self.assertTrue(set(SUPPORTED_TOOL_NAMES)<=actual)
        body=model.payload('Could you search?',{})
        content=json.loads(body['messages'][-1]['content'])
        self.assertIn('product_capabilities',content)
        self.assertIn('No internet search',content['product_capabilities']['limitations'][0])
        wire=model.WireRoute(intent='help',conversational_reply='I cannot browse the internet.')
        with patch.object(model,'_post_json',return_value=self.response(wire.model_dump())):
            decision,_=await model.classify('Could you research online?',{},'a'*32)
        self.assertEqual(decision.conversational_reply,wire.conversational_reply)
        self.assertIsNone(decision.target_task_id)

    async def test_compact_prompt_keeps_authority_and_budget(self):
        from app.ai.groq_gateway import estimate
        body=model.payload('What can you do?',{})
        self.assertLess(estimate(body),3400)
        self.assertEqual(body['max_completion_tokens'],1024)
        self.assertIn('Never invent',model.SYSTEM)
        self.assertIn('exact current-message quotes',model.SYSTEM)
        self.assertIn('permissions or posting approval',model.SYSTEM)

    async def test_supplier_answer_has_no_document_target(self):
        context={'task_id':'a'*32,'draft_id':'b'*32,'can_continue':True}
        wire=model.WireRoute(intent='task_reply',context_relation='continue_current',
            explicit_fields=[{'path':'party_name','value':'Sharma Traders','quote':'Sharma Traders'}])
        with patch.object(model,'_post_json',return_value=self.response(wire.model_dump())):
            decision,usage=await model.classify('Supplier Sharma Traders hai',context,'a'*32)
        self.assertEqual(decision.target_task_id,'a'*32)
        self.assertIsNone(decision.target_draft_id)
        self.assertEqual(decision.explicit_fields[0].value,'Sharma Traders')

    async def test_truncated_or_malformed_output_does_not_get_repaired(self):
        for response in (self.response({},finish='length'),self.response({'handler':'shell'})):
            with patch.object(model,'_post_json',return_value=response) as post:
                with self.assertRaises((ValueError,model.RoutingOutputError)):
                    await model.classify('stock bata',{},'a'*32)
            post.assert_called_once()

    async def test_uninitialized_model_never_transmits(self):
        with patch.object(model,'ready',return_value=False),patch.object(model,'_post_json') as post:
            with self.assertRaises(model.RoutingNotSent):await model.classify('help',{},'a'*32)
        post.assert_not_called()

    async def test_master_creation_and_restrictions_semantic_contract(self):
        from app.services.routing.intent_router import first_step
        context={'task_id':'a'*32,'draft_id':'b'*32,'can_continue':True,'attachment_index':[]}
        wire=model.WireRoute(intent='master_creation',context_relation='continue_current',
            document_draft_id='b'*32,master_targets=['supplier'])
        with patch.object(model,'_post_json',return_value=self.response(wire.model_dump())):
            decision,_=await model.classify('Please create the missing supplier in Tally',context,'c'*32)
        self.assertEqual(decision.intent,'master_creation')
        self.assertEqual(decision.handler,'domain_continuation')
        self.assertEqual(first_step(decision,context)['arguments'],
                         {'draft_id':'b'*32,'create_supplier':True,'create_items':False})

        negated=model.WireRoute(intent='document_question',context_relation='continue_current',
            document_draft_id='b'*32,document_fields=['party_name','invoice_total'],
            restrictions=['no_master_creation'])
        with patch.object(model,'_post_json',return_value=self.response(negated.model_dump())):
            neg_dec,_=await model.classify('Do not create any supplier or item; just show the current bill',context,'d'*32)
        self.assertEqual(neg_dec.handler,'domain_document')
        self.assertEqual(neg_dec.restrictions,['no_master_creation'])

        conflict=model.WireRoute(intent='master_creation',context_relation='continue_current',
            restrictions=['no_master_creation'])
        with patch.object(model,'_post_json',return_value=self.response(conflict.model_dump())):
            with self.assertRaises(model.RoutingOutputError):
                await model.classify('Create supplier',context,'e'*32)


if __name__=='__main__':unittest.main()
