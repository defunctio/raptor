// Project a square at a fixed isometric angle, with independently animated elevations.
function machine(){
 const rep=(n,fn)=>Array.from({length:n},(_,i)=>fn(i)).join('');
 const shade=(id,colors,v=false)=>`<linearGradient id="${id}" x2="${v?0:1}" y2="${v?1:0}">${colors.split(' ').map((a,k,ar)=>{let [hex,o]=a.split('/');return `<stop offset="${k/(ar.length-1)}" stop-color="#${hex}" stop-opacity="${o||1}"/>`}).join('')}</linearGradient>`;
 const line=(d,c,w=1,a=1,cls='')=>`<path d="${d}" fill="none" stroke="${c}" stroke-width="${w}" opacity="${a}" ${cls}/>`;
 const pt=(x,y,r,c,o=1)=>`<circle cx="${x}" cy="${y}" r="${r}" fill="${c}" opacity="${o}"/>`;
 const diamond=(r,y,b=12)=>`M${-b} ${y-.40*(r-b)} Q0 ${y-.4*r-.8} ${b} ${y-.40*(r-b)} L${r-b} ${y-.4*b} Q${r+.6} ${y} ${r-b} ${y+.4*b} L${b} ${y+.4*(r-b)} Q0 ${y+.4*r+.8} ${-b} ${y+.4*(r-b)} L${b-r} ${y+.4*b} Q${-r-.6} ${y} ${b-r} ${y-.4*b} Z`;
 const front=(r,y,b=12)=>`M${-r+b*.48} ${y} Q${-r+b*.48} ${y+b*.2} ${-r+b} ${y+.4*b} L${-b} ${y+.4*(r-b)} Q0 ${y+.4*r+.8} ${b} ${y+.4*(r-b)} L${r-b} ${y+.4*b} Q${r-b*.48} ${y+b*.2} ${r-b*.48} ${y}`;
 const slab=(r,y,h,top,side,edge,l=1)=>{
 let b=12;
 return `<path d="${diamond(r,y+h)}" fill="url(#${side})" stroke="${edge}" stroke-width=".8"/>
 <path d="M${b*.48-r} ${y+h}v-${h} H${r-b*.48}v${h}Z" fill="url(#${side})"/>
 <path d="${diamond(r,y)}" fill="url(#${top})" stroke="${edge}" stroke-width="${l}"/>`};
 const ring=(r,y,c,w=1,o=1,dash='',speed='')=>`<g transform="translate(0 ${y})scale(1 .4)"><circle r="${r}" fill="none" stroke="${c}" stroke-width="${w}" opacity="${o}" ${dash?'stroke-dasharray="'+dash+'"':''} class="${speed}"/></g>`;
 let seed=48267;const random=()=>((seed=seed*16807%2147483647)/2147483647);
 const svg=`<svg viewBox="0 0 800 650" class="drawing" aria-hidden="true" fill="none" stroke-linejoin="round">
 <defs>
 ${shade('edge','7d76ae 202039 14142e 19182c 393252 141229 0e1020 18182d 494269')}
 ${shade('metal','8478c1 34305c 2d284a 46416b 777094 292741 292044 292647 494076')}
 ${shade('chip','211f3b 16152c 232044 15132e 1b1737')}
 ${shade('chipTop','4d4383 27224e 1d1b40 2f245d 554790')}
 ${shade('prism','a899ff 4229c1 8674ff 432db2 dfceff 5a46f5 3920a8 563bea c8a6ff')}
 ${shade('cool','9adfff 5c6ffc 62f5ff 7777ff dbffff 5091ff 596bff 69c6ff 9dffff')}
 ${shade('channel','5056a3 191256 2d2e81 25166d 41419c')}
 ${shade('frame','f9cfff 9379ff dcbdff a886ff f9eaff 9b85ff c092ff 9582ff e0cbff')}
 ${shade('glassL','cebeff/.31 946aff/.15 954bff/.05 8340ff/.03 966aff/.16 9d67ff/.31')}
 ${shade('glassR','8056ff/.36 5627de/.20 3721da/.08 3556ff/.18 a08bff/.36')}
 ${shade('top','a89cff/.36 8456ff/.20 b392ff/.22 986fff/.34 b398ff/.5',true)}
 ${shade('faceGlow','afa2ff/.22 6741ed/.01 582eff/.02 8542ff/.44',true)}
 ${shade('beams','9f6fff/0 a17aff/.4 c291ff/0',true)}
 <radialGradient id="glow"><stop stop-color="#e2ceff"/><stop offset=".17" stop-color="#ba89ff" stop-opacity=".9"/><stop offset=".54" stop-color="#793aff" stop-opacity=".4"/><stop offset="1" stop-color="#6823ff" stop-opacity="0"/></radialGradient>
 <radialGradient id="tint"><stop stop-color="white" offset=".42"/><stop stop-color="#000" offset="1"/></radialGradient>
 <mask id="fadegrid" x="-650" y="-450" width="1300" height="900" maskUnits="userSpaceOnUse"><ellipse rx="640" ry="390" fill="url(#tint)"/></mask>
 <filter id="soft" x="-80%" y="-80%" width="260%" height="260%"><feGaussianBlur stdDeviation="4"/></filter>
 <filter id="halation" x="-100%" y="-100%" width="300%" height="300%"><feGaussianBlur stdDeviation="11"/></filter>
 <filter id="shine" x="-100%" y="-100%" width="300%" height="300%"><feGaussianBlur stdDeviation="2.8" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter>
 <pattern id="wires" width="50" height="20" patternUnits="userSpaceOnUse"><path d="M0 0 50 20M0 20 50 0" stroke="#927dff" stroke-width=".65" opacity=".5"/></pattern>
 <pattern id="mesh" width="6" height="6" patternUnits="userSpaceOnUse"><circle cx="1" cy="1" r=".7" fill="#c4adff" opacity=".43"/></pattern>
 <pattern id="shutter" width="2" height="4" patternUnits="userSpaceOnUse"><path d="M0 1H2" stroke="#d3bbff" stroke-width=".7" opacity=".23"/></pattern>
 </defs>
 <g transform="translate(397 0)">
 <g transform="translate(0 499)" mask="url(#fadegrid)">
 <rect x="-650" y="-450" width="1300" height="900" fill="url(#wires)" opacity=".39"/>
 ${[1,-1].map(s=>`<g transform="scale(${s} 1)">${rep(23,i=>{
  let x=22+9*i,y=100-.4*x+4,t=52+random()*129,k=20+random()*72,sign=i%3===0?1:-1;
  let xx=x+t+k+160,yy=y+.4*t+64*(i<11?1:-1);
  const d=`M${x} ${y} l${t} ${.4*t} h${k} L${xx} ${yy}`;
  return line(d,'#836bff',i%5?1.15:2,random()*.36+.17)+pt(x+t,y+t*.4,1.7,'#bda6ff',.52)+(i%3===0?line(d,'#ac8fff',1.8,.9,`class="pulseWire" style="animation-delay:-${i*.73}s"`):'')
 })}${rep(10,i=>{
  let x=19+20*i,y=-100+.4*x,t=70+random()*144;
  let d=`M${x} ${y}l${t} ${-.4*t} h61 l210 -84`;
  return line(d,'#956cff',1.1,.38)+pt(x+t,y-t*.4,2.4,'#beabff',.75)+(i%3===0?line(d,'#bb8dff',2,.98,`class="pulseWire" style="animation-delay:-${i*.55}s"`):'')
 })}</g>`).join('')}</g>
 <g class="stars">
 ${rep(135,i=>{let x=random()*740-370,y=random()*525+44;return `<g class="dust" style="animation-delay:-${random()*9}s;animation-duration:${3+random()*6}s">${pt(x,y,random()*1.65+.4,i%2?'#c1a3ff':'#7e87ff',.35+random()*.55)}${i%13==1?line(`M${x-3.7} ${y}h7.4m-3.7 -3.7v7.4`,'#e7dfff',1,.95):''}</g>`})}</g>
 <g class="hostArt">
 <ellipse cy="505" rx="331" ry="148" fill="url(#glow)" opacity=".36"/>
 ${line(diamond(255,495),'#af77ff',8,.7,'filter="url(#halation)"')}
 ${[1,-1].map(s=>`<g transform="scale(${s} 1)">${rep(28,i=>{
 let x=23+7.48*i,y=599-.4*x;
 return `<path d="M${x} ${y}l17 6.8v6l8 3.2 4 -1.6v-5l-21 -8.4" fill="#463f71" stroke="#070712" stroke-width="1.4"/>`+line(`M${x} ${y}l19 7.6v5l7 2.8`,i%4?'#aea3d8':'#dfdaff',1.6,.84)})}</g>`).join('')}
 ${slab(244,488,14,'chipTop','edge','#65589d')}
 ${slab(238,481,8,'chip','prism','#a480ff')}
 ${line(front(238,485),'#ad80ff',3,.95,'filter="url(#shine)"')}
 ${slab(246,451,26,'chipTop','edge','#847eae',1.4)}
 ${line(front(246,454),'#ded9ff',1,.37)}
 ${[1,-1].map(s=>`<g transform="scale(${s} 1)"><g transform="matrix(1 -.4 0 1 0 549)">${rep(18,i=>`<rect x="${24+i*5}" y="6" width="3.1" height="11" rx="1.2" fill="#080716" stroke="#514978" stroke-width=".65"/>`)}
 ${rep(4,i=>`<rect class="led" style="animation-delay:-${i/3}s" x="${174+11*i}" y="10" width="6" height="3.4" rx="1.2" fill="${s==1?'#83edff':'#cda6ff'}" filter="url(#shine)"/>`)}
 ${line('M127 12h32','#8573d2',1.4,.5)}</g>
 <g transform="matrix(1 -.4 1 .4 0 549)">${rep(24,i=>`<rect x="${12+i*4.5}" y="-11" width="1.6" height="6" fill="#dfcfff" opacity=".43"/>`)}</g>
 </g>`).join('')}
 <path d="${diamond(226,451)}" stroke="#9184d7" fill="url(#chip)" stroke-width="1.4"/>
 <path d="${diamond(216,451)}" fill="url(#wires)" opacity=".5"/>
 ${line(diamond(197,451),'#6543ff',6,1,'filter="url(#soft)"')}
 ${line(diamond(204,451),'#aa87ff',1.6)}
 <ellipse cy="448" rx="200" ry="70" fill="url(#glow)"/>
 </g>
 <g class="linkArt">
 ${rep(14,i=>{let x=(i-6.5)*27,y=415-Math.abs(x)*.4;return line(`M${x} ${y}v88`,'url(#beams)',2.4,.8)+line(`M${x} ${y+86}v-88`,'#8dcaff',1.7,.95,`class="pulseUp" style="animation-delay:-${i*.23}s"`)})}
 ${slab(207,395,13,'channel','cool','#8e9bff',1.5)}
 ${line(front(207,406),'#8be0ff',2.1,1,'filter="url(#shine)"')}
 <path d="${diamond(200,395)}" fill="url(#wires)" stroke="#997dff" stroke-width=".9"/>
 ${line(diamond(185,395),'#8b88ff',1,.95,'stroke-dasharray="4 2"')}
 ${line(front(207,398),'#dfdcff',1.35,1)}
 <ellipse cy="389" rx="205" ry="77" fill="url(#glow)"/>
 </g>
 <g class="chamber">
 <g class="glassBase">
 ${line(diamond(173,338),'#6f39ff',18,1,'filter="url(#halation)"')}
 ${slab(178,325,18,'prism','prism','#ede3ff',1.6)}
 ${line(front(178,339),'#ad92ff',2,1,'filter="url(#shine)"')}
 <path d="${diamond(174,325)}" fill="#271365" stroke="#bea6ff"/>
 <path d="${diamond(173,325)}" fill="url(#mesh)" stroke="#c9b4ff"/>
 ${ring(110,325,'#986bff',2,.85,'5 6','spin')}
 ${ring(98,325,'#efe2ff',1.8,1)}
 ${ring(87,325,'#b695ff',6,.9,'39 13 8 6 44 130','counter')}
 ${ring(71,325,'#b78fff',1.8,.85,'2 6','spin')}
 <ellipse cy="325" rx="118" ry="49" fill="url(#glow)"/>
 <ellipse cy="325" rx="63" ry="20" fill="url(#glow)" filter="url(#shine)"/>
 </g>
 <g class="canopy"><path d="M-172 325V104L0 35 172 104V325L0 256Z" fill="#6128fc" fill-opacity=".14" stroke="#8c6eff" stroke-width="1.6"/>
 ${line('M0 35V263','#a377ff',1,.65)}
 ${line('M-167 322V107L0 40 167 107V322','#bb99ff',1,.7,'stroke-dasharray="2 6"')}
 <path d="M-172 104 0 35 172 104 0 173Z" fill="url(#top)" stroke="url(#frame)" stroke-width="2"/>
 <path d="M-162 104 0 39 162 104 0 169Z" fill="url(#mesh)" stroke="#b794ff" stroke-width="1"/>
 <path d="M-172 104 0 35 172 104 0 173Z" fill="none" stroke="#9c71ff" filter="url(#soft)" stroke-width="4"/>
 </g>
 <g class="ascend">
 ${rep(53,i=>{let x=random()*304-152,y=random()*156+172;return `<g class="dust" style="animation-duration:${2+random()*5}s;animation-delay:-${random()*6}s">${pt(x,y,random()*1.7+.65,'#dbbeff',.8)}</g>`})}
 <path d="M-66 324 -83 222H83L66 324Z" fill="url(#beams)" opacity=".65"/>
 </g>
 <g class="botArt"><g class="floater"><image x="-113" y="99" width="226" height="226" href="${avatar}" /></g></g>
 <g class="canopy">
 <path d="M-172 104 0 173V394L-172 325Z" fill="url(#glassL)"/>
 <path d="M172 104 0 173V394L172 325Z" fill="url(#glassR)"/>
 <path d="M-172 104 0 173 172 104V325L0 394 -172 325Z" fill="url(#faceGlow)" opacity=".65"/>
 <path d="M-172 104 0 173 172 104V325L0 394 -172 325Z" fill="url(#shutter)" opacity=".19"/>
 <path d="M-172 104 0 173 172 104V325L0 394 -172 325Z" stroke="url(#frame)" stroke-width="1.7" opacity=".88"/>
 ${line('M0 173V394','#c9c2ff',1.3,.53)}
 ${line('M-168 107V322L0 389 168 322V107','#a38bff',1,.85)}
 ${line('M-171 104V324M171 104V324M0 173V392','#ab65ff',4,.85,'filter="url(#soft)"')}
 ${[1,-1].map(s=>`<g transform="scale(${s} 1)">${line('M144 315l17 -7V285M161 144V120L144 127M19 369L10 366V353M144 102L118 92','#dfccff',1.6,.85)}
 ${rep(32,i=>line(`M156 ${150+i*4}l${i%5?-3:-7} ${i%5?1.2:2.8}`,'#c6baff',.8,.75))}
 ${pt(172,104,4,'white',.95)}${pt(172,104,19,'url(#glow)')}${pt(172,104,2.2,'white')}
 </g>`).join('')}
 <g class="scanner">${line('M-172 113 0 182 172 113','#c5bbff',1.5,.85,'filter="url(#shine)"')}</g>
 </g></g>
 <g class="guideLines">
 ${[['M-94 194h-39l-82 -82h-41',-94,194],['M171 156h34l34 -34h28',171,156],['M189 412h46l45 -45h10',189,412],['M-169 499h-76l-38 38h-24',-169,499]].map(([d,x,y],i)=>`<g class="wireLabel l${i}">${line(d,i==2?'#74d4ff':'#b398ff',1,.86)}${pt(x,y,8,'#a28aff',.2)}${pt(x,y,4,i==2?'#80deff':'#ccbaff')}${pt(x,y,2.1,'white')}</g>`).join('')}
 </g>
 </g></svg>`;
 return `<div class="aura"></div>${svg}${['Agent','Linux VM','Virtio link','Host'].map((name,i)=>`<button class="tag l${i}" data-layer="${i}" aria-label="Inspect ${name}">${name} ${ico('Plus',12)}</button>`).join('')}`;
}
