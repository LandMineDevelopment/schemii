import assert from "node:assert/strict";
import test from "node:test";
import { domainOptions } from "#model/model-api.js";
import { createAsyncValueSelect, uniqueValueOptions } from "../../src/schemii/common/web/assets/async-value-select.js";

function documentStub() {
  class Node extends EventTarget {
    constructor() { super(); this.children=[]; this.style={}; this.attributes={}; this.classList={toggle(){}}; this.scrollHeight=200; }
    append(...nodes) { this.children.push(...nodes); }
    replaceChildren(...nodes) { this.children=nodes; }
    setAttribute(k,v) { this.attributes[k]=v; }
    removeAttribute(k) { delete this.attributes[k]; }
    querySelectorAll() { return this.children.filter(n=>n.attributes.role==="option"); }
    closest() { return null; }
    contains(node) { return this===node || this.children.some(n=>n.contains(node)); }
    focus() { this.dispatchEvent(new Event("focus")); }
    scrollIntoView() {}
    getBoundingClientRect() { return {top:20,bottom:56,left:10,width:300}; }
    remove() {}
  }
  const doc=new EventTarget(); doc.createElement=()=>new Node(); doc.body=new Node();
  doc.defaultView=Object.assign(new EventTarget(),{innerWidth:360,innerHeight:700}); return doc;
}
const settle=()=>new Promise(resolve=>setTimeout(resolve,0));
function setup(options) {
  const documentRef=documentStub();
  const select=createAsyncValueSelect({documentRef,...options});
  const input=select.root.children[1].children[0];
  return {documentRef,select,input};
}

test("data options preserve case, whitespace, and primitive type",()=>{
  assert.deepEqual(uniqueValueOptions(["A","a"," A ",1,"1",false,"false",null,"A"].map(value=>({value}))).map(o=>o.value),["A","a"," A ",1,"1",false,"false"]);
});

test("single commits preserve typed values and do not reopen on focus",async()=>{
  let committed;
  const {documentRef,select,input}=setup({loadOptions:async()=>[{value:false,label:"No"}],onChange:v=>committed=v});
  input.dispatchEvent(new Event("click")); await settle();
  const list=documentRef.body.children[0];
  list.children[0].dispatchEvent(new Event("click"));
  assert.equal(committed,false); assert.equal(input.value,"No"); assert.equal(list.hidden,true);
  input.focus(); assert.equal(list.hidden,true); select.destroy();
});

test("multiple selections survive searches and chips remove exact values",async()=>{
  let committed;
  const {documentRef,select,input}=setup({multiple:true,value:["A"],loadOptions:async q=>q ? [{value:"a",label:"Lower"}] : [{value:"A",label:"Upper"}],onChange:v=>committed=v});
  input.dispatchEvent(new Event("click")); await settle();
  input.value="lower"; input.dispatchEvent(new Event("input"));
  await new Promise(resolve=>setTimeout(resolve,230));
  const list=documentRef.body.children[0]; list.children[0].dispatchEvent(new Event("click"));
  assert.deepEqual(committed,["A","a"]);
  assert.equal(list.children[0].attributes["aria-selected"],"true");
  select.root.children[0].children[0].dispatchEvent(new Event("click"));
  assert.deepEqual(committed,["a"]); select.destroy();
});

test("modal ownership and stale asynchronous response suppression",async()=>{
  let resolve;
  const {documentRef,select,input}=setup({loadOptions:()=>new Promise(r=>resolve=r)});
  const dialog=documentRef.createElement("dialog"); select.root.closest=()=>dialog;
  input.dispatchEvent(new Event("click"));
  assert.equal(dialog.children[0].attributes.role,"listbox");
  select.destroy(); resolve([{value:"late"}]); await settle();
  assert.equal(dialog.children[0].hidden,true);
  assert.equal(input.attributes["aria-expanded"],"false");
});

test("loader failure is visible rather than becoming an empty list",async()=>{
  const {documentRef,select,input}=setup({loadOptions:async()=>{throw new Error("Read permission denied");}});
  input.dispatchEvent(new Event("click")); await settle();
  assert.equal(documentRef.body.children[0].children[0].textContent,"Read permission denied"); select.destroy();
});

test("hiding and reopening aborts the old task and ignores its late result", async () => {
  let resolve, aborted = 0, reads = 0;
  const first = new Promise(done => { resolve = done; });
  first.abort = () => { aborted++; };
  const { documentRef, select, input } = setup({
    value: 2, loadOptions: () => ++reads === 1 ? first : [{ value: 1 }, { value: 2 }],
  });
  input.dispatchEvent(new Event("click"));
  documentRef.hidden = true;
  documentRef.dispatchEvent(new Event("visibilitychange"));
  assert.equal(aborted, 1);
  documentRef.hidden = false;
  input.dispatchEvent(new Event("click"));
  resolve([{ value: "late" }]);
  await settle();
  const list = documentRef.body.children[0];
  assert.equal(list.children.length, 2);
  assert.equal(input.attributes["aria-activedescendant"], list.children[1].id);
  list.querySelectorAll = () => assert.fail("arrow navigation scanned the list");
  input.dispatchEvent(Object.assign(new Event("keydown"), { key: "ArrowUp" }));
  assert.equal(input.attributes["aria-activedescendant"], list.children[0].id);
  assert.equal(list.children[1].attributes["aria-selected"], "true");
  select.destroy();
});

test("closing a Schemoo value picker cancels a late reservation and releases the cursor", async t => {
  const calls = [];
  let release;
  t.mock.method(globalThis, "fetch", async (path, { method }) => {
    if (method === "POST") return new Promise(resolve => { release = resolve; });
    calls.push([method, path]);
    return new Response(null, { status: 204 });
  });
  let task;
  const { input, select } = setup({
    loadOptions: search => {
      task = domainOptions({ model: { id: "m", revision: 1 } }, {
        draft: { nodes: [], edges: [], fields: [], scopes: [] }, domain: { column: "id" }, search,
      });
      return task;
    },
  });
  input.dispatchEvent(new Event("click"));
  input.dispatchEvent(Object.assign(new Event("keydown"), { key: "Escape" }));
  release(Response.json({ executionUrl: "/query", execution: { status: "succeeded", results: [{ id: "r" }] } }));
  await assert.rejects(task, /cancelled/);
  assert.deepEqual(calls, [["DELETE", "/query"], ["DELETE", "/query/results/r"]]);
  select.destroy();
});
