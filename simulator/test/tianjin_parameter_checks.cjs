const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../tianjin_sim/static/app.js'), 'utf8');
const body = source.slice(source.indexOf('function renderAlgorithmParameters()'), source.indexOf('function updateCapacityNote()'));
const controls = {};
const profile = {custom:true, values:{ride_penalty_mode:'quadratic',ride_weight:1,flag:false}};
const select = {tagName:'SELECT',type:'select-one',value:'quadratic',dataset:{algorithmParam:'ride_penalty_mode'},reportValidity:()=>true};
const numeric = {tagName:'INPUT',type:'number',value:'1',dataset:{algorithmParam:'ride_weight'},reportValidity:()=>true};
const checkbox = {tagName:'INPUT',type:'checkbox',checked:false,dataset:{algorithmParam:'flag'},reportValidity:()=>true};
const context = {
  $: id => controls[id] ||= {}, esc: String,
  profileForCurrent:()=>profile, persistParameters:()=>{},syncParameterDisabled:()=>{},updateCapacityNote:()=>{},
  document:{querySelectorAll:()=>[select,numeric,checkbox]},
  selectedAlgorithm:{project:'xiaotang2',display_name:'当前算法',engine:'cruise_solver',parameters:{
    defaults:{...profile.values},fields:{
      ride_penalty_mode:{type:'string',enum:['quadratic','linear'],title:'绕行曲线'},
      ride_weight:{type:'number',minimum:0,title:'权重'},flag:{type:'boolean',title:'开关'}
    }}}, parameterProfiles:{}, running:false
};
vm.createContext(context);vm.runInContext(body,context);
context.renderAlgorithmParameters();
assert.match(controls['algorithm-parameter-fields'].innerHTML, /<select/);
assert.match(controls['algorithm-parameter-fields'].innerHTML, /value="quadratic" selected/);
select.value='linear';select.oninput();
numeric.value='2';numeric.oninput();checkbox.checked=true;checkbox.oninput();
const values = context.readAlgorithmParameters();
assert.equal(values.ride_penalty_mode,'linear');assert.equal(values.ride_weight,2);assert.equal(values.flag,true);
assert.match(controls['algorithm-parameters'].textContent,/候车20分钟/);
console.log('Parameter select rendering and serialization passed.');
