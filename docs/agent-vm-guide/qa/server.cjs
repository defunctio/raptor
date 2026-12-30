require("http").createServer((req,res)=>{
 if(!['/','/index.html'].includes(req.url)){res.writeHead(req.url==='/favicon.ico'?204:404);res.end();return}
 res.writeHead(200,{'Content-Type':'text/html; charset=utf-8','Cache-Control':'no-store'});require('fs').createReadStream('index.html').pipe(res)
}).listen(6798,'127.0.0.1');
