"""Template selection, frozen instructions and client reuse must agree."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from docx import Document

from data_access.context import DataError
from runtime.config import build_options, prepare_capability_assets
from runtime.prompt_assembly import load_prompt_assets
from runtime.data_services import RunServices
from runtime.prompt_documents import MAX_DOCUMENT_BYTES, read_documents
from runtime.template_assets import load_template, stage_template


class TemplateDocumentTests(unittest.TestCase):
    def test_doublehigh_annual_guide_exposes_flexible_six_part_outline(self):
        guide = (Path(__file__).resolve().parents[1] /
                 'capability_packs/document-writing/templates/doublehigh-annual/writing-guide.md').read_text(encoding='utf-8')
        headings = [
            '摘要与范围',
            '项目群与建设任务',
            '资金安排与执行',
            '建设执行与问题',
            '反馈情况',
            '结论与待补材料',
        ]
        positions = [guide.index(heading) for heading in headings]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('二级标题', guide)
        self.assertIn('可按实际数据', guide)
        for requirement in ('封面为独立一页', '显示页码 1', '表题与表头及第一行同页',
                            '重新渲染并复查', '保留模板已有的分节与页码字段',
                            '编制日期', '本报告数据截止'):
            self.assertIn(requirement, guide)

    def test_doublehigh_annual_template_has_a4_cover_and_numbered_body_section(self):
        template = Document(Path(__file__).resolve().parents[1] /
                            'capability_packs/document-writing/templates/doublehigh-annual/template.docx')
        self.assertEqual(len(template.sections), 2)
        cover, body = template.sections
        self.assertAlmostEqual(cover.page_width.mm, 210, delta=1)
        self.assertAlmostEqual(cover.page_height.mm, 297, delta=1)
        self.assertEqual(cover.start_type, 2)  # WD_SECTION.NEW_PAGE
        self.assertFalse(cover.header._element.xpath('.//w:p[.//w:t]'))
        self.assertFalse(cover.footer._element.xpath('.//w:p[.//w:t]'))
        self.assertEqual(body._sectPr.xpath('./w:pgNumType/@w:start'), ['1'])
        self.assertTrue(any('PAGE' in code for code in body.footer._element.xpath('.//w:instrText/text()')))
        cover_elements = template.element.body.xpath('./w:sdt[1]/preceding-sibling::*')
        self.assertEqual(
            [(node.xpath('./w:pPr/w:pStyle/@w:val'), ''.join(node.xpath('.//w:t/text()')))
             for node in cover_elements],
            [(['Title'], '双高项目群〔年份〕年度建设报告'), (['CoverDate'], 'YYYY年M月D日')],
        )
        self.assertTrue(template.element.body.xpath('./w:sdt[1]/w:sdtContent/w:p[1]/w:pPr/w:pageBreakBefore'))
        self.assertEqual(template.styles['Title'].paragraph_format.alignment, 1)  # WD_ALIGN_PARAGRAPH.CENTER
        self.assertEqual(template.styles['Title'].font.size.pt, 22)
        self.assertEqual(template.styles['Heading 1'].font.size.pt, 16)
        self.assertEqual(template.styles['Heading 2'].font.size.pt, 14)
        self.assertEqual(template.styles['Heading 3'].font.size.pt, 12)
        self.assertEqual(template.styles['Normal'].font.size.pt, 12)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.directory = self.root / 'capability'
        self.directory.mkdir()
        self.capability = {'name':'document-writing', '_directory':str(self.directory),
                         '_body':'COMMON_RULES',
                         'templates':['alpha', 'beta'], 'data':{'access':'optional','sourceRefs':['source-a']},
                         'tools':['office','documents','artifacts']}
        for name in ('alpha','beta'):
            directory = self.directory / 'templates' / name
            directory.mkdir(parents=True)
            path = directory / 'template.docx'
            Document().save(path)
            self.save(directory/'template.json', {'template_key':name,
                'capabilities':['document-writing'], 'version':1,
                'assets':{'docx':{'file':'template.docx','sha256':sha256(path.read_bytes()).hexdigest()},
                    'writing_guide':'writing-guide.md'},
                'data':{'source_roles':{'hpm':'source-a'},'scope_roles':{}},
                'report':{'file_name':'report.docx'}})
            (directory/'writing-guide.md').write_text('REPORT_ADAPTER\n'+name.upper()+'_GUIDE',encoding='utf-8')
        for name, value in [('runtime.config.PROJECT_ROOT', self.root),
                            ('runtime.config.load_execution_entry', None)]:
            patcher = patch(name, return_value={'capability': self.capability}) if value is None else patch(name,value)
            patcher.start(); self.addCleanup(patcher.stop)
        patcher = patch('runtime.template_assets.load_template', side_effect=self.load)
        patcher.start(); self.addCleanup(patcher.stop)

    @staticmethod
    def save(path, data):
        path.write_text(json.dumps(data),encoding='utf-8')

    def load(self, name, capability, *, entry=None):
        return load_template(name,capability,entry=entry or self.capability)

    def payload(self, name=None):
        payload={'capability_ref':'document-writing'}
        if name is not None: payload['_template_key']=name
        return payload

    def test_selected_guide_only_and_no_template_for_uploaded_reference(self):
        for name, present, absent in [('alpha','ALPHA_GUIDE','BETA_GUIDE'),('beta','BETA_GUIDE','ALPHA_GUIDE')]:
            prompt=prepare_capability_assets(self.payload(name))['prompt']
            self.assertIn('COMMON_RULES',prompt)
            self.assertIn('REPORT_ADAPTER',prompt)
            self.assertIn(present,prompt)
            self.assertNotIn(absent,prompt)
        with patch('data_access.connections.load_config',return_value={}), patch.dict('os.environ',{},clear=True):
            options=build_options(self.payload())
        self.assertIn('COMMON_RULES',options.system_prompt['append'])
        for marker in ('ALPHA_GUIDE','BETA_GUIDE','REPORT_ADAPTER'):
            self.assertNotIn(marker,options.system_prompt['append'])
        self.assertNotIn('reports',options.mcp_servers)
        self.assertEqual(Path(options.mcp_servers['office']['args'][0]).name, 'office_mcp.py')
        self.assertEqual(options.mcp_servers['office']['args'][-2:], ['officecli', 'mcp'])
        self.assertIn('documents',options.mcp_servers)
        self.assertNotIn('docx',options.mcp_servers)

    def test_declared_documents_order_and_unregistered_file_exclusion(self):
        directory=self.directory/'templates/alpha'
        config=json.loads((directory/'template.json').read_text())
        config['assets']['writing_guide']='second.md'
        self.save(directory/'template.json',config)
        (directory/'second.md').write_text('SECOND_GUIDE')
        (directory/'unregistered.md').write_text('HIDDEN_GUIDE')
        prompt=prepare_capability_assets(self.payload('alpha'))['prompt']
        self.assertIn('SECOND_GUIDE',prompt)
        self.assertNotIn('ALPHA_GUIDE',prompt)
        self.assertNotIn('HIDDEN_GUIDE',prompt)

    def test_same_file_cannot_be_injected_as_instruction_and_template_via_alias(self):
        self.capability['instructionRefs'] = ['./templates/alpha/writing-guide.md']
        template = self.load('alpha', 'document-writing')
        with self.assertRaisesRegex(RuntimeError, '重复'):
            load_prompt_assets(self.capability, template=template)

    def test_human_only_template_owner_is_rejected_even_with_an_ordinary_guide_name(self):
        target = self.directory / 'templates/not_for_model'
        (self.directory / 'templates/alpha').rename(target)
        config = json.loads((target/'template.json').read_text(encoding='utf-8'))
        self.save(target/'template.json', {**config, 'template_key': 'not_for_model'})
        self.capability['templates'] = ['not_for_model']
        with self.assertRaisesRegex(DataError, 'TEMPLATE_DOCUMENT_INVALID'):
            self.load('not_for_model', 'document-writing')

    def test_guide_mutation_changes_next_run_revision_but_not_frozen_prompt(self):
        payload=self.payload('alpha')
        before=deepcopy(prepare_capability_assets(payload))
        (self.directory/'templates/alpha/writing-guide.md').write_text('UPDATED_GUIDE')
        self.assertEqual(prepare_capability_assets(payload),before)
        after=prepare_capability_assets(self.payload('alpha'))
        self.assertNotEqual(before['revision'],after['revision'])
        self.assertNotEqual(before['template_revision'],after['template_revision'])
        self.assertIn('UPDATED_GUIDE',after['prompt'])
        # Reusing the same business payload with a new selection cannot reuse the old guide.
        payload['_template_key']='beta'
        self.assertIn('BETA_GUIDE',prepare_capability_assets(payload)['prompt'])

    def test_rules_refresh_per_turn_without_rebuilding_connection(self):
        from runtime.config import client_connection_fingerprint
        old=self.payload('alpha')
        before=client_connection_fingerprint(old)
        json.dumps(old)
        self.capability['_body'] = 'CHANGED_COMMON'
        self.assertEqual(before,client_connection_fingerprint(old))
        new=self.payload('alpha')
        self.assertEqual(before,client_connection_fingerprint(new))
        self.assertIn('CHANGED_COMMON',prepare_capability_assets(new)['prompt'])
        self.assertNotIn('CHANGED_COMMON',prepare_capability_assets(old)['prompt'])
        beta=self.payload('beta')
        self.assertEqual(before,client_connection_fingerprint(beta))
        self.assertIn('BETA_GUIDE',prepare_capability_assets(beta)['prompt'])

    def test_invalid_guides_are_rejected_before_agent_start(self):
        directory=self.directory/'templates/alpha'
        original=json.loads((directory/'template.json').read_text())
        invalid=[None,'missing.md','../beta/writing-guide.md',
                 'private.not_for_model.md',str(directory/'writing-guide.md'),'config.json']
        for names in invalid:
            with self.subTest(names=names):
                changed=deepcopy(original); changed['assets']['writing_guide']=names
                self.save(directory/'template.json',changed)
                with self.assertRaisesRegex(DataError,'TEMPLATE_DOCUMENT_INVALID'):
                    prepare_capability_assets(self.payload('alpha'))
        self.save(directory/'template.json',original)
        for content in ('', 'a'*(MAX_DOCUMENT_BYTES+1)):
            (directory/'writing-guide.md').write_text(content)
            with self.assertRaisesRegex(DataError,'TEMPLATE_DOCUMENT_INVALID'):
                self.load('alpha','document-writing')

    def test_rejects_cross_platform_absolute_paths_and_total_prompt_overflow(self):
        for name in ('C:/secret.md', '//server/share/secret.md'):
            with self.assertRaises(RuntimeError): read_documents(self.directory,[name])
        template=self.load('alpha','document-writing')
        template['_documents']=[{'name':str(n),'text':'a'*23000} for n in range(4)]
        with self.assertRaisesRegex(RuntimeError,'总量'):
            load_prompt_assets(self.capability,template=template)

    def test_disabled_or_wrong_capability_template_is_rejected(self):
        with self.assertRaisesRegex(DataError,'TEMPLATE_FORBIDDEN'):
            self.load('alpha','conversation')
        self.capability['templates'].remove('alpha')
        with self.assertRaisesRegex(DataError,'TEMPLATE_FORBIDDEN'):
            prepare_capability_assets(self.payload('alpha'))

    def test_staged_copy_is_repeatable_and_never_overwrites_edits(self):
        template=self.load('alpha','document-writing')
        source=template['_docx'].read_bytes()
        staged=stage_template(template,self.root/'run-a')
        self.assertEqual(staged.read_bytes(),source)
        self.assertEqual(stage_template(template,self.root/'run-a'),staged)
        other=stage_template(template,self.root/'run-b')
        self.assertNotEqual(staged,other)
        staged.write_bytes(b'changed')
        with self.assertRaisesRegex(DataError,'TEMPLATE_COPY_MODIFIED'):
            stage_template(template,self.root/'run-a')
        self.assertEqual(staged.read_bytes(),b'changed')
        self.assertEqual(template['_docx'].read_bytes(),source)
        self.assertEqual(other.read_bytes(),source)

    def test_changed_source_cannot_be_staged_with_frozen_digest(self):
        template=self.load('alpha','document-writing')
        template['_docx'].write_bytes(b'changed')
        with self.assertRaisesRegex(DataError,'TEMPLATE_MISMATCH'):
            stage_template(template,self.root/'run')

    def test_registered_template_requires_run_workspace(self):
        with patch('runtime.config.create_run_services',return_value=RunServices([])):
            with self.assertRaisesRegex(DataError,'TEMPLATE_WORKSPACE_REQUIRED'):
                build_options(self.payload('alpha'))

    def test_draft_publication_preserves_source_and_staged_reference(self):
        from tools.artifacts import publish_artifact
        source=self.directory/'templates/alpha/template.docx'
        document=Document()
        document.add_heading('Construction progress',1)
        document.add_paragraph('Template example')
        document.add_table(rows=1,cols=2).cell(0,0).text='Metric'
        document.save(source)
        original=source.read_bytes()
        work=self.root/'session/work'
        staged=stage_template(self.load('alpha','document-writing'),work)
        self.assertEqual(Document(staged).paragraphs[0].text,'Construction progress')
        self.assertEqual(len(Document(staged).tables),1)
        draft=Document(staged)
        draft.paragraphs[1].text='Evidence still required'
        from docx.shared import RGBColor
        draft.paragraphs[1].runs[0].font.color.rgb=RGBColor(255,192,0)
        output=work/'draft.docx'
        draft.save(output)
        result=publish_artifact(output,'report.docx',work,self.root/'session/deliverables',self.root/'session')
        self.assertEqual(source.read_bytes(),original)
        self.assertEqual(staged.read_bytes(),original)
        self.assertTrue(result)
        published=self.root/'session/deliverables'/result['artifactId']/'content'
        self.assertEqual(Document(published).paragraphs[1].text,'Evidence still required')
        self.assertEqual(str(Document(published).paragraphs[1].runs[0].font.color.rgb),'FFC000')

    def test_source_change_after_prompt_freeze_rejects_agent_start(self):
        payload=self.payload('alpha')
        prepare_capability_assets(payload)
        payload.update(session_directory=str(self.root/'session'),work_directory=str(self.root/'session/work'),
                       deliverables_directory=str(self.root/'session/output'))
        (self.directory/'templates/alpha/writing-guide.md').write_text('NEW_RULES')
        with patch('runtime.config.create_run_services',return_value=RunServices([])):
            with self.assertRaisesRegex(DataError,'TEMPLATE_MISMATCH'):
                build_options(payload)
