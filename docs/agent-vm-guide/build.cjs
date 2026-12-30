const fs=require('fs'), sharp=require('sharp');
const read=f=>fs.readFileSync(f,'utf8');
const embed=f=>fs.readFileSync('art/'+f).toString('base64');
const data=require('lucide').icons;
const runtime=JSON.parse(read('src/runtime.json'));
const code=['main','scene','tour','lab','guides','build'].map(p=>read('src/'+p+'.js')).join('\n');
const icons={};
for (const i of read('src/icons.txt').trim().split(/\s+/)){
 if(!data[i]) throw new Error(i);
 icons[i]=data[i].map(([tag,attr])=>'<'+tag+' '+Object.entries(attr).map(([k,v])=>k+'="'+v+'"').join(' ')+'/>').join('');
}
async function make(){
const pic=await sharp('art/agent.png').webp({quality:92}).toBuffer()
const img='data:image/webp;base64,'+pic.toString('base64');
const fonts={'Manrope':'manrope','Space':'space-grotesk','Plex':'plex'};
const font=Object.entries(fonts).map(([name,f])=>'@font-face{font-family:'+name+';src:url(data:font/woff2;base64,'+embed(f+'.woff2')+') format("woff2");font-weight:'+(name=='Plex'?'500':'300 800')+';font-display:swap}').join('\n');
const licenses=Object.values(fonts).map(f=>read('art/'+f+'.license')).join('\n')+read(require.resolve('lucide').split('/dist/')[0]+'/LICENSE');
const html=read('src/index.html').replace('/*STYLE*/',()=>font+'\n'+read('src/site.css')).replace('/*CODE*/',()=>'const runtime='+JSON.stringify(runtime)+',icons='+JSON.stringify(icons)+',avatar="'+img+'";\n'+code).replace('<!--LIC-->',()=>'<script type="text/plain" id="licenses">'+licenses+'</script>');
if(process.argv.includes('--check')){
 if(read('index.html')!==html)throw Error('Standalone page is stale. Run node build.cjs')
}else fs.writeFileSync('index.html',html);
console.log('RAPTOR',html.length);
}make();
