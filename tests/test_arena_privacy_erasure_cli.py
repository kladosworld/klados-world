"""CLI contract and sanitized operator diagnostics; synthetic connections only."""
import io
import os
import unittest
from contextlib import redirect_stdout,redirect_stderr
from unittest.mock import patch
from psycopg import OperationalError
from psycopg.errors import UndefinedTable
from arena import privacy_erasure

ARGS=['--subject','alder','--operator','operator','--reference','case','--all-authored']


class ErasureCLITests(unittest.TestCase):
 def invoke(self,*,error=None,environment=None):
  out,err=io.StringIO(),io.StringIO()
  with patch.dict(os.environ,environment if environment is not None else {'ARENA_DATABASE_URL':'postgresql://synthetic','ARENA_DSN':'unused-legacy'},clear=True),patch.object(privacy_erasure.db,'connect') as connect,patch.object(privacy_erasure,'erase',side_effect=error,return_value={'applied':False}) as erase,redirect_stdout(out),redirect_stderr(err):
   code=privacy_erasure.main(ARGS)
  return code,out.getvalue(),err.getvalue(),connect,erase
 def test_canonical_database_url_only_and_success_contract(self):
  code,out,err,connect,_=self.invoke()
  self.assertEqual(code,0);connect.assert_called_once_with('postgresql://synthetic');self.assertIn('"applied": false',out);self.assertEqual(err,'')
 def test_missing_canonical_environment_refuses_without_legacy_fallback(self):
  code,out,err,connect,_=self.invoke(environment={'ARENA_DSN':'do-not-use'})
  self.assertEqual(code,1);self.assertEqual(out,'');self.assertIn('ARENA_DATABASE_URL is required',err);connect.assert_not_called();self.assertNotIn('do-not-use',err)
 def test_known_domain_refusals_are_actionable_and_unexpected_values_private(self):
  for reason in ('Society must already be paused','Workers must be quiesced','Verified request attestation and exact fresh preview digest required'):
   with self.subTest(reason=reason):
    code,out,err,_,_=self.invoke(error=privacy_erasure.ErasureRefused(reason));self.assertEqual(code,1);self.assertEqual(out,'');self.assertIn(reason,err)
  for error in (ValueError('PRIVATE INPUT MUST NOT PRINT'),RuntimeError('PRIVATE INPUT MUST NOT PRINT')):
   code,out,err,_,_=self.invoke(error=error);self.assertEqual(err,'private_erasure_refused\n');self.assertNotIn('PRIVATE',out+err)
 def test_database_and_schema_errors_do_not_dump_sensitive_exception_details(self):
  with patch.dict(os.environ,ARENA_DATABASE_URL='synthetic'),patch.object(privacy_erasure.db,'connect',side_effect=OperationalError('SECRET PASSWORD')),redirect_stderr(io.StringIO()) as err:
   self.assertEqual(privacy_erasure.main(ARGS),1)
  self.assertIn('Database connection unavailable',err.getvalue());self.assertNotIn('SECRET',err.getvalue())
  code,out,err,_,_=self.invoke(error=UndefinedTable('SECRET SQL TEXT'))
  self.assertEqual(code,1);self.assertIn('schema_unavailable',err);self.assertNotIn('SECRET',err)
