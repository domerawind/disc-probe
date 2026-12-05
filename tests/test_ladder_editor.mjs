// Spatial-ladder colour in the editor (walk W4): the colour panel offers a model instead of a colour table, and a
// fill writes colour.method = spatial-ladder with the chosen viewing, stability and field size.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {Editor} from '../discprobe/web/home/design/editor-ui.mjs';

const read=f=>JSON.parse(fs.readFileSync(new URL('../discprobe/web/home/design/'+f,import.meta.url),'utf8'));
const data=read('pose-swatches.json');

function editor({loaded=true}={}){
  const ed=Object.create(Editor.prototype);
  const px={width:2,height:2,data:new Uint8ClampedArray(16)};
  const s={media:'dvd',cell:.02,selections:[],activeMask:null,assignments:[],selected:1,
    materials:[{id:'background',spec:'B9'},{id:'dark',spec:'A5'}],
    layers:[{id:1,kind:'image',name:'picture',px,w:2,h:2,width:20,height:20,x:0,y:0,rot:0,visible:true,locked:false}],
    scene:{preset:'design',rig:{phone:'iphone17pro',height:'21'}}};
  const errors=[];
  Object.assign(ed,{h:{state:()=>s,lang:()=>'zh',checkpoint(){},changed(){},draw(){},status(){},dom:()=>null,error:m=>errors.push(m)},
    options:{target:'layer',fillKind:'material',pattern:'diamond',coordinates:'cartesian',pitch_mm:5,size_mm:.75,angle_deg:0,
      effect:'flow',y1:55,y2:100,colourMethod:'fitted',ladderView:'rig',ladderField:600,ladderStability:.5},
    palette:{swatches:[{id:'red',spec:'66',rgb:[255,0,0]}]},errors,rigState:loaded?'ready':'loading',rigData:loaded?data:null,rigSets:{}});
  if(loaded)ed.addSets(data);
  return ed;
}

// the panel: a method switch, the model and its viewing settings; no direction arrow for a model fill
const ed=editor();
assert.equal(ed.rigOpen(),true);
ed.options.colourMethod='spatial-ladder';
ed.ladderInfo={loaded:true,name:'ladder-demo.npz',path:'designs/ladder-demo.npz',carriers:89,slots:30,cycle_length:89,spatial:true,synthetic:true};
let html=ed.materialsHTML();
assert.match(html,/data-ed-choice="colourMethod" data-value="fitted" aria-pressed="false"/);
assert.match(html,/data-ed-choice="colourMethod" data-value="spatial-ladder" aria-pressed="true"/);
assert(html.includes('实拍查表')&&html.includes('梯度配色'));
assert.match(html,/data-ed-action="ladder-import"/);
assert.match(html,/data-ed-action="ladder-demo"/);
assert.match(html,/data-ed-action="ladder-clear"[^>]*>/);
assert(!/data-ed-action="ladder-clear"[^>]*disabled/.test(html),'a loaded model can be cleared');
assert.match(html,/type="file"[^>]*accept="\.npz,\.json"/);
assert(html.includes('89 载波')&&html.includes('30 槽位')&&html.includes('立体')&&html.includes('演示模型'));
assert.match(html,/data-ed-choice="ladderView" data-value="rig" aria-pressed="true"/);
assert.match(html,/data-ed-choice="ladderView" data-value="eye" aria-pressed="false"/);
assert.match(html,/data-ed="ladderField"/);
assert.match(html,/data-ed="ladderStability"/);
assert(html.includes('场分辨率')&&html.includes('稳定度')&&html.includes('观察方式'));
// a demo model says plainly that it cannot burn the predicted colours, and that the gradient needs several angles
assert(html.includes('只能用来确认接线'),'the demo model warns that it cannot burn real colour');
assert(html.includes('多个视角'),'the panel says the gradient needs several viewing angles');
assert(!html.includes('data-ed="directionArrow"'),'no direction arrow for a model fill');
assert.doesNotMatch(html,/id="ed-colour-action-help"/,'a loaded model leaves nothing to fix');

// no model yet: the panel says so and the fill button waits
ed.ladderInfo={loaded:false,name:null,path:null,synthetic:false};
html=ed.materialsHTML();
assert(html.includes('还没加载梯度模型。'));
assert.match(html,/data-ed-action="ladder-clear"[^>]*disabled/);
assert.match(html,/id="ed-colour-action-help"/);

// a failed import is reported in the panel
ed.ladderError='bad npz';
assert(ed.materialsHTML().includes('梯度模型加载失败'));

// fitted mode keeps the old panel: palette reason and the direction arrow
ed.ladderError=null;ed.options.colourMethod='fitted';html=ed.materialsHTML();
assert.doesNotMatch(html,/data-ed-action="ladder-import"/);
assert.match(html,/data-ed="directionArrow"/);

// a fill writes the model assignment, replacing the picture's earlier colour fill
ed.options.colourMethod='spatial-ladder';
ed.ladderInfo={loaded:true,name:'ladder-demo.npz',path:'designs/ladder-demo.npz',carriers:89,slots:30,spatial:true,synthetic:true};
ed.options.fillKind='colour';ed.options.ladderView='eye';ed.options.ladderField=900;ed.options.ladderStability=.65;
ed.s.assignments=[{id:'old',layer:1,material:'dark'}];
ed.fill();
// every earlier fill on the picture goes: the solver only reads a ladder colour that is the first fill
assert.equal(ed.s.assignments.length,1,'the material fill is dropped so the ladder colour leads');
const colour=ed.s.assignments.at(-1);
assert.equal(colour.layer,1);
assert.deepEqual(colour.colour,{method:'spatial-ladder',viewing:'eye',stability:.65,field_size:900});
assert.equal(Object.hasOwn(colour.colour,'model'),false,'the model is not copied into the work');

// a second fill replaces the first instead of stacking
ed.options.ladderView='rig';ed.options.ladderField=600;ed.options.ladderStability=.5;
ed.fill();
assert.equal(ed.s.assignments.length,1);
assert.equal(ed.s.assignments.at(-1).colour.viewing,'rig');
assert.equal(ed.s.assignments.at(-1).colour.field_size,600);

// changing a setting updates the existing fill in place (no second assignment)
ed.options.ladderField=1200;ed.options.ladderStability=.3;
ed.ladderChanged();
assert.equal(ed.s.assignments.at(-1).colour.field_size,1200);
assert.equal(ed.s.assignments.at(-1).colour.stability,.3);

// without a loaded model the fill refuses and changes nothing
ed.s.assignments=[];ed.ladderInfo={loaded:false};
ed.errors.length=0;ed.fill();
assert.deepEqual(ed.errors,['先加载梯度模型，才能生成配色。']);
assert.equal(ed.s.assignments.length,0);

// a locked picture is not filled either
ed.ladderInfo={loaded:true,path:'designs/x.npz'};ed.s.layers[0].locked=true;ed.errors.length=0;ed.fill();
assert.equal(ed.s.assignments.length,0);

console.log('ladder editor: method switch, model panel, fill and in-place updates');
