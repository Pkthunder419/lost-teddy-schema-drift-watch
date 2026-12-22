import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from schema_drift_watch.watch import compare, read_document, InputError


def doc():
    return {
        "openapi": "3.0.3", "info": {"title": "Synthetic", "version": "1"},
        "paths": {"/items": {
            "post": {
                "parameters": [{"in":"query","name":"limit","schema":{"type":"integer"}}],
                "requestBody": {"content":{"application/json":{"schema":{
                    "type":"object", "properties":{"name":{"type":"string"}, "choice":{"type":"string","enum":["a","b"]}},
                }}}},
                "responses": {"201": {"description":"Created","content":{"application/json":{"schema":{
                    "type":"object","properties":{"id":{"type":"integer"},"note":{"type":"string"}},"required":["id"],
                }}}}},
            }
        }},
    }


def operation(d):
    return d["paths"]["/items"]["post"]


def body(d):
    return operation(d)["requestBody"]["content"]["application/json"]["schema"]


def output(d):
    return operation(d)["responses"]["201"]["content"]["application/json"]["schema"]


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.old=doc()
        self.new=copy.deepcopy(self.old)

    def result(self, strict=False):
        return compare(self.old,self.new,strict)

    def codes(self):
        return {f["code"] for f in self.result()["findings"]}

    def test_identical(self):
        self.assertTrue(self.result(True)["passed"])
        self.assertEqual(self.result(True)["counts"],{"breaking":0,"unknown":0,"info":0})

    def test_removed_path(self):
        del self.new["paths"]["/items"]
        self.assertIn("path_removed", self.codes())

    def test_removed_operation(self):
        del self.new["paths"]["/items"]["post"]
        self.assertIn("operation_removed", self.codes())

    def test_template_rename_unknown(self):
        self.old["paths"]["/item/{id}"]={}
        self.new["paths"]["/item/{name}"]={}
        self.assertNotIn("path_removed", self.codes())
        self.assertFalse(self.result(True)["passed"])

    def test_required_parameter(self):
        operation(self.new)["parameters"][0]["required"]=True
        self.assertIn("parameter_newly_required", self.codes())

    def test_path_level_parameter_override(self):
        self.old["paths"]["/items"]["parameters"]=[{"in":"query","name":"limit","required":True,"schema":{"type":"integer"}}]
        self.new["paths"]["/items"]["parameters"]=copy.deepcopy(self.old["paths"]["/items"]["parameters"])
        # Operation-level override of path-level declaration is still optional.
        self.assertTrue(self.result(True)["passed"])

    def test_request_newly_required(self):
        operation(self.new)["requestBody"]["required"]=True
        self.assertIn("request_body_newly_required", self.codes())

    def test_required_property(self):
        body(self.new)["required"]=["name"]
        self.assertIn("input_required_changed", self.codes())

    def test_readonly_request_not_required(self):
        body(self.new)["properties"]["serverId"]={"type":"string","readOnly":True}
        body(self.new)["required"]=["serverId"]
        self.assertNotIn("input_required_changed", self.codes())

    def test_input_type_changed(self):
        body(self.new)["properties"]["name"]["type"]="integer"
        self.assertIn("input_type_changed",self.codes())

    def test_input_type_widened(self):
        operation(self.new)["parameters"][0]["schema"]["type"]="number"
        self.assertTrue(self.result(True)["passed"])

    def test_input_enum_narrowed(self):
        body(self.new)["properties"]["choice"]["enum"]=["a"]
        self.assertIn("input_enum_changed", self.codes())

    def test_enum_new_restriction(self):
        body(self.new)["properties"]["name"]["enum"]=["x"]
        self.assertIn("input_enum_changed",self.codes())

    def test_boolean_enum_complete_no_break(self):
        body(self.old)["properties"]["name"]={"type":"boolean"}
        body(self.new)["properties"]["name"]={"type":"boolean","enum":[True,False]}
        self.assertTrue(self.result(True)["passed"])

    def test_reference_readonly_not_required(self):
        for d in (self.old,self.new):
            d["components"]={"schemas":{"Hidden":{"type":"string","readOnly":True}}}
            body(d)["properties"]["serverId"]={"$ref":"#/components/schemas/Hidden"}
        body(self.new)["required"]=["serverId"]
        self.assertNotIn("input_required_changed",self.codes())

    def test_input_media_removed(self):
        operation(self.new)["requestBody"]["content"]={}
        self.assertIn("input_media_removed", self.codes())

    def test_wildcard_media_unknown(self):
        c=operation(self.new)["requestBody"]["content"]
        c["application/*"]=c.pop("application/json")
        self.assertNotIn("input_media_removed", self.codes())
        self.assertFalse(self.result(True)["passed"])

    def test_media_budget_unknown(self):
        operation(self.new)["requestBody"]["content"]={
            "application/x-" + str(i): {} for i in range(257)
        }
        self.assertIn("manual_review", self.codes())
        self.assertFalse(self.result(True)["passed"])

    def test_status_removed(self):
        operation(self.new)["responses"]={"200":{"description":"Success"}}
        self.assertIn("success_status_removed", self.codes())

    def test_status_fallback_unknown(self):
        operation(self.new)["responses"]={"2XX":{"description":"Success"}}
        self.assertNotIn("success_status_removed", self.codes())
        self.assertFalse(self.result(True)["passed"])

    def test_response_media_removed(self):
        operation(self.new)["responses"]["201"]["content"]={}
        self.assertIn("output_media_removed", self.codes())

    def test_required_response_property_removed(self):
        del output(self.new)["properties"]["id"]
        output(self.new)["required"]=[]
        self.assertIn("output_required_changed", self.codes())

    def test_optional_response_property_removed(self):
        del output(self.new)["properties"]["note"]
        self.assertIn("optional_response_property_removed", self.codes())
        self.assertTrue(self.result(True)["passed"])

    def test_output_type_widened(self):
        output(self.new)["properties"]["id"]["type"]="number"
        self.assertIn("output_type_changed", self.codes())

    def test_output_type_narrowed(self):
        output(self.old)["properties"]["id"]["type"]="number"
        self.assertTrue(self.result(True)["passed"])

    def test_local_reference_changed(self):
        for d in (self.old,self.new):
            d["components"]={"schemas":{"item/name":{"type":"string"}}}
            body(d)["properties"]["name"]={"$ref":"#/components/schemas/item~1name"}
        self.new["components"]["schemas"]["item/name"]["type"]="integer"
        self.assertIn("input_type_changed",self.codes())

    def test_remote_reference_unknown(self):
        body(self.new)["properties"]["name"]={"$ref":"https://example.invalid/schema"}
        self.assertTrue(self.result()["passed"])
        self.assertFalse(self.result(True)["passed"])
        self.assertIn("manual_review",self.codes())

    def test_recursive_reference_unknown(self):
        for d in (self.old,self.new):
            d["components"]={"schemas":{"Node":{"type":"object","properties":{"child":{"$ref":"#/components/schemas/Node"}}}}}
            body(d)["properties"]["name"]={"$ref":"#/components/schemas/Node"}
        self.assertFalse(self.result(True)["passed"])

    def test_advanced_composition_unknown(self):
        body(self.new)["oneOf"]=[{"type":"object"}]
        self.assertNotIn("input_type_changed",self.codes())
        self.assertFalse(self.result(True)["passed"])

    def test_constraint_changes_unknown(self):
        body(self.old)["properties"]["name"]["maxLength"]=20
        body(self.new)["properties"]["name"]["maxLength"]=10
        self.assertIn("manual_review",self.codes())
        self.assertFalse(self.result(True)["passed"])

    def test_boolean_enum_not_equal_number(self):
        body(self.old)["properties"]["choice"]={"enum":[True,1]}
        body(self.new)["properties"]["choice"]={"enum":[1]}
        self.assertIn("input_enum_changed",self.codes())

    def test_repeatable(self):
        body(self.new)["required"]=["choice","name"]
        self.assertEqual(self.result(),self.result())

    def test_invalid_json_and_cli_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            a,b=Path(tmp)/"old.json",Path(tmp)/"new.json"
            a.write_text(json.dumps(self.old))
            b.write_text(json.dumps(self.new))
            base=[sys.executable,"-m","schema_drift_watch",str(a),str(b)]
            self.assertEqual(subprocess.run(base,capture_output=True).returncode,0)
            body(self.new)["required"]=["name"]
            b.write_text(json.dumps(self.new))
            r=subprocess.run(base,capture_output=True,text=True)
            self.assertEqual(r.returncode,2)
            self.assertFalse(json.loads(r.stdout)["passed"])
            b.write_text('{"openapi":"3.0.0","paths":{},"paths":{}}')
            self.assertEqual(subprocess.run(base,capture_output=True).returncode,3)
            with self.assertRaises(InputError):
                read_document(b)


if __name__=="__main__":
    unittest.main()
