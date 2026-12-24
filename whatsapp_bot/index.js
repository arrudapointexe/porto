const wppconnect = require('@wppconnect-team/wppconnect');
const { execFile, spawn } = require('child_process');
const fs = require('fs');
const path = require('path');
const express = require('express');
const app = express();
app.use(express.json({ limit: '25mb' }));

// ==============================================================
// CONFIGURAÇÕES DO ROBÔ DE AT NO WHATSAPP
// ==============================================================
// true  = MODO TESTE: responde APENAS no seu privado (ignora todos os grupos!)
// false = MODO PRODUÇÃO: responde nos GRUPOS_PERMITIDOS (e nos números de teste)
const MODO_TESTE_PVD = false;

// Seu número no formato 55+DDD+Número (com e sem o 9º dígito para garantir compatibilidade)
const NUMEROS_TESTE_PVD = ['5531971463005', '553171463005'];

// Grupos liberados para o robô de AT (os demais ficam comentados até liberar)
const GRUPOS_PERMITIDOS = [
    '120363431581631440@g.us',
    '120363400595483358@g.us',
    '120363142128658382@g.us',
];

// Tempo que o bot aguarda para juntar todas as fotos de um mesmo álbum (enviadas em conjunto)
const TEMPO_ESPERA_ALBUM_MS = 4500;

// Janela (em ms) para fotos/códigos enviados sem gatilho antes do motorista digitar "AT"/"Confere"
const JANELA_FOTOS_RECENTES_MS = 120000;

// Janela (em ms) para aceitar foto/código logo após o motorista digitar "AT"/"Confere" primeiro
const JANELA_GATILHO_PENDENTE_MS = 25000;

// Palavra-gatilho padronizada: aceita "AT", "#AT", "Pedir AT", "teste_at" e variações de "confer..." (confere, conferir, confer)
const REGEX_GATILHO_AT = /(?:^|[\s\n])(#?at|teste_at|confer[a-zà-ÿ]*)(?:$|[\s\n.,!?:;-])/i;

// Prefixo das próprias respostas do bot (evita loop infinito ao testar no próprio privado)
const REGEX_RESPOSTA_BOT = /^(AT20\d{6}[A-Z0-9]{2,16}$|📦 \*Verificação Shopee|✅ `BR|🚚 `BR|↩️ `BR|⚠️ `BR|⛔ `BR|❌ \*Foto|❌ Erro no robô|🔒 \*Sessão da Shopee|🚨 \*Acareação|✍️ Assinatura —|📸 Foto da Baixa —|📸 Comprovante —|🌡️ \*TERMÔMETRO|🟧 \*Shopee Em Rota)/;

const PYTHON_PATH = 'C:\\bots\\venv\\Scripts\\python.exe';
const SCRIPT_PATH = 'C:\\bots\\shopee_at_automator.py';
const SHOPEE_WORKER_URL = 'http://127.0.0.1:3002';
let shopeeWorkerProc = null;

async function iniciarShopeeWorker() {
    try {
        const res = await fetch(`${SHOPEE_WORKER_URL}/health`, { signal: AbortSignal.timeout(1500) });
        if (res.ok) {
            console.log('⚡ Worker Shopee SPX já está ativo na porta 3002!');
            return;
        }
    } catch (_) { }

    if (shopeeWorkerProc && !shopeeWorkerProc.killed) return;
    console.log('🚀 Iniciando Worker persistente da Shopee SPX (porta 3002)...');
    shopeeWorkerProc = spawn(PYTHON_PATH, [SCRIPT_PATH, '--worker', '--port', '3002', '--idle', '900'], {
        cwd: 'C:\\bots',
        windowsHide: false,
    });
    shopeeWorkerProc.stderr.on('data', (chunk) => {
        const txt = String(chunk || '').trim();
        if (txt) console.log(txt);
    });
    shopeeWorkerProc.stdout.on('data', (chunk) => {
        const txt = String(chunk || '').trim();
        if (txt) console.log('[SPX WORKER]', txt);
    });
    shopeeWorkerProc.on('exit', (code) => {
        console.warn(`⚠️ Worker Shopee SPX encerrado (code=${code}).`);
        shopeeWorkerProc = null;
    });
}

function encerrarShopeeWorker() {
    if (shopeeWorkerProc && !shopeeWorkerProc.killed) {
        try { shopeeWorkerProc.kill(); } catch (_) { }
        shopeeWorkerProc = null;
    }
}
process.on('exit', encerrarShopeeWorker);
process.on('SIGINT', () => { encerrarShopeeWorker(); process.exit(0); });
process.on('SIGTERM', () => { encerrarShopeeWorker(); process.exit(0); });

// ==============================================================
// ESTADO EM MEMÓRIA (ÁLBUNS + FILA SEQUENCIAL)
// ==============================================================
const recentMediaByKey = {};    // key -> [{ msgObj, time }]
const recentCodesByKey = {};    // key -> [{ code, time }]
const pendingTriggerByKey = {}; // key -> { time, replyId } (quando o usuário manda "AT"/"Confere" primeiro e o BR/foto logo depois)
const pendingAlbumsByKey = {};  // key -> { chatId, replyToMsgId, mediaMsgs: [], extraCodes: Set, timer }
const sentByBotIds = new Set(); // evita loop em mensagens enviadas pelo próprio bot
const processedMsgIds = new Set(); // evita processar a mesma mensagem 2x (ex: reemissão HD do WhatsApp)
const ciphertextPendingIds = new Set(); // evita múltiplos pollers para a mesma mensagem ciphertext aguardando descriptografia
const resolvedDestinoCache = new Map(); // cache de destino resolvido (ex: 5531971463005@c.us -> 278842648350765@lid)
let meuProprioLid = null; // LID oficial da conta conectada (ex: 278842648350765@lid)
const processingQueue = [];
let isProcessingQueue = false;

function extrairDigitos(valor) {
    return String(valor || '').replace(/\D/g, '');
}

function ehNumeroTeste(idOuNumero) {
    const digitos = extrairDigitos(idOuNumero);
    if (!digitos) return false;
    return NUMEROS_TESTE_PVD.some((num) => {
        const n = extrairDigitos(num);
        return digitos === n || digitos.endsWith(n.slice(-8));
    });
}

function obterChatDestino(msg) {
    // Se você enviar uma mensagem para si mesmo no privado, msg.fromMe === true e o chat é msg.to (ou msg.chatId)
    const bruto = msg.fromMe ? (msg.to || msg.chatId || msg.from) : (msg.from || msg.chatId);
    return extrairIdSerializado(bruto) || String(bruto || '');
}

function chatAutorizado(msg, chatId) {
    const idStr = String(chatId || '');
    // Ignora canais (newsletters) e status/broadcast
    if (idStr.endsWith('@newsletter') || idStr.endsWith('@broadcast') || String(msg.from || '').endsWith('@newsletter')) {
        return false;
    }

    const isGroup = Boolean(msg.isGroupMsg) || idStr.endsWith('@g.us');

    if (MODO_TESTE_PVD) {
        if (isGroup) return false;
        // Só autoriza o PRÓPRIO chat privado (nunca conversas com terceiros onde msg.from é você!)
        if (meuProprioLid && idStr === meuProprioLid) return true;
        if (ehNumeroTeste(idStr)) return true;
        if (!msg.fromMe && ehNumeroTeste(msg.from)) return true;
        return false;
    }

    if (isGroup) {
        if (GRUPOS_PERMITIDOS.length === 0) return false;
        return GRUPOS_PERMITIDOS.includes(idStr);
    }
    if (meuProprioLid && idStr === meuProprioLid) return true;
    if (ehNumeroTeste(idStr)) return true;
    if (!msg.fromMe && ehNumeroTeste(msg.from)) return true;
    return false;
}

function ehMidiaImagem(msg) {
    if (!msg) return false;
    if (msg.type === 'image') return true;
    if (msg.isMedia && String(msg.mimetype || '').startsWith('image/')) return true;
    return false;
}

function extrairCodigosBR(texto) {
    const matches = String(texto || '').toUpperCase().match(/\bBR[A-Z0-9]{10,20}\b/g);
    return matches ? [...new Set(matches)] : [];
}

function limparFotosAntigas(key) {
    const agora = Date.now();
    if (recentMediaByKey[key]) {
        recentMediaByKey[key] = recentMediaByKey[key].filter((item) => (agora - item.time) < JANELA_FOTOS_RECENTES_MS);
        if (recentMediaByKey[key].length === 0) {
            delete recentMediaByKey[key];
        }
    }
    if (recentCodesByKey[key]) {
        recentCodesByKey[key] = recentCodesByKey[key].filter((item) => (agora - item.time) < JANELA_FOTOS_RECENTES_MS);
        if (recentCodesByKey[key].length === 0) {
            delete recentCodesByKey[key];
        }
    }
    if (pendingTriggerByKey[key] && (agora - pendingTriggerByKey[key].time) >= JANELA_GATILHO_PENDENTE_MS) {
        delete pendingTriggerByKey[key];
    }
}

function enfileirarLote(client, chatId, replyToMsgId, mediaMsgs, extraCodes = []) {
    processingQueue.push({ client, chatId, replyToMsgId, mediaMsgs, extraCodes });
    if (isProcessingQueue) {
        console.log(`⏳ [FILA] Lote de ${chatId} enfileirado (posição ${processingQueue.length}) — aguardando lote atual terminar sem sobrepor...`);
    }
    processarFila();
}

async function processarFila() {
    if (isProcessingQueue) return;
    isProcessingQueue = true;

    while (processingQueue.length > 0) {
        const job = processingQueue.shift();
        await executarLotePython(job);
    }

    isProcessingQueue = false;
}

async function responderSegura(client, chatId, texto, replyToMsgId) {
    try {
        const sent = await client.reply(chatId, texto, replyToMsgId);
        if (sent && sent.id) {
            const idStr = typeof sent.id === 'string' ? sent.id : (sent.id._serialized || '');
            if (idStr) sentByBotIds.add(idStr);
        }
    } catch (e) {
        try {
            const sent = await client.sendText(chatId, texto);
            if (sent && sent.id) {
                const idStr = typeof sent.id === 'string' ? sent.id : (sent.id._serialized || '');
                if (idStr) sentByBotIds.add(idStr);
            }
        } catch (e2) {
            console.error('❌ Falha ao enviar resposta no WhatsApp:', e2);
        }
    }
}

async function executarLotePython({ client, chatId, replyToMsgId, mediaMsgs, extraCodes }) {
    const arquivosTemp = [];
    const argumentos = [];

    try {
        // 1. Baixa todas as imagens do álbum/lote em RESOLUÇÃO COMPLETA (decryptFile priorizado sobre thumbnail)
        for (let i = 0; i < mediaMsgs.length; i++) {
            const mediaMsg = mediaMsgs[i];
            try {
                let bufferImg = null;

                // Tentativa 1: decryptFile (baixa e descriptografa a imagem em alta resolução do servidor do WhatsApp)
                if (typeof client.decryptFile === 'function') {
                    try {
                        const dec = await client.decryptFile(mediaMsg);
                        if (Buffer.isBuffer(dec) && dec.length > 0) {
                            bufferImg = dec;
                        }
                    } catch (errDec) {
                        console.warn(`⚠️ decryptFile falhou na mídia ${i + 1} (${errDec.message}), tentando downloadMedia...`);
                    }
                }

                // Tentativa 2 (fallback): downloadMedia
                if (!bufferImg || bufferImg.length < 5000) {
                    const messageId = mediaMsg.id || mediaMsg;
                    const b64 = await client.downloadMedia(messageId);
                    if (b64) {
                        const base64Data = String(b64).replace(/^data:.*?base64,/, '');
                        const buf2 = Buffer.from(base64Data, 'base64');
                        if (!bufferImg || buf2.length > bufferImg.length) {
                            bufferImg = buf2;
                        }
                    }
                }

                if (!bufferImg || bufferImg.length === 0) continue;

                const mimetype = mediaMsg.mimetype || 'image/jpeg';
                const ext = (mimetype.split('/')[1] || 'jpg').split(';')[0] || 'jpg';
                const filename = `temp_${Date.now()}_${i}.${ext}`;
                const filepath = path.join(__dirname, filename);

                fs.writeFileSync(filepath, bufferImg);
                // Salva cópia da última foto para diagnóstico caso precise inspecionar
                try {
                    fs.writeFileSync(path.join(__dirname, 'debug_ultima_foto.jpg'), bufferImg);
                } catch (_) { }

                console.log(`🖼️ Foto ${i + 1} baixada: ${(bufferImg.length / 1024).toFixed(1)} KB`);
                arquivosTemp.push(filepath);
                argumentos.push(filepath);
            } catch (errDl) {
                console.error(`⚠️ Erro ao baixar mídia ${i + 1}:`, errDl.message);
            }
        }

        // 2. Inclui eventuais códigos BR... digitados diretamente na legenda/mensagem
        for (const cod of extraCodes) {
            argumentos.push(cod);
        }

        if (argumentos.length === 0) {
            await responderSegura(client, chatId, '❌ Não foi possível baixar as imagens enviadas. Tente enviar novamente.', replyToMsgId);
            return;
        }

        console.log(`🚀 Processando lote com ${arquivosTemp.length} foto(s) e ${extraCodes.length} código(s) digitado(s) para ${chatId}...`);

        let output = '';
        let usouWorker = false;

        const primeiroRemetente = (mediaMsgs && mediaMsgs[0] && (mediaMsgs[0].notifyName || mediaMsgs[0].sender?.pushname || mediaMsgs[0].sender?.name || mediaMsgs[0].author || mediaMsgs[0].from)) || '';
        try {
            const respWorker = await fetch(`${SHOPEE_WORKER_URL}/processar`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    entradas: argumentos,
                    chatId: String(chatId || ''),
                    remetente: String(primeiroRemetente || ''),
                }),
                signal: AbortSignal.timeout(310000),
            });
            if (respWorker.ok) {
                const dataWorker = await respWorker.json();
                output = String(dataWorker.resposta || '').trim();
                usouWorker = true;
                console.log(`⚡ [SPX WORKER] Concluído em ${dataWorker.tempo_s || '?'}s ->`, output || '(vazio)');
            }
        } catch (errWorker) {
            console.warn(`⚠️ Worker Shopee indisponível (${errWorker.message}), usando execução avulsa...`);
            iniciarShopeeWorker();
        }

        if (!usouWorker) {
            await new Promise((resolve) => {
                execFile(
                    PYTHON_PATH,
                    [SCRIPT_PATH, ...argumentos],
                    { maxBuffer: 10 * 1024 * 1024 },
                    async (error, stdout, stderr) => {
                        if (stderr && stderr.trim()) {
                            console.warn('[PYTHON STDERR]', stderr.trim());
                        }
                        output = (stdout || '').trim();
                        console.log('[PYTHON RESPOSTA]', output || '(vazio)');
                        if (!output && error) {
                            output = '❌ Erro ao rodar script de AT: ' + error.message;
                        }
                        resolve();
                    }
                );
            });
        }

        for (const fp of arquivosTemp) {
            try {
                if (fs.existsSync(fp)) fs.unlinkSync(fp);
            } catch (_) { }
        }

        if (!output) {
            output = '⚠️ O robô não retornou resultado. Tente novamente.';
        }

        const partes = output.split(/\r?\n---SEPARAR_MSG---\r?\n/).map((p) => p.trim()).filter(Boolean);
        for (const parte of partes) {
            await responderSegura(client, chatId, parte, replyToMsgId);
        }
    } catch (e) {
        for (const fp of arquivosTemp) {
            try {
                if (fs.existsSync(fp)) fs.unlinkSync(fp);
            } catch (_) { }
        }
        console.error('ERRO INTERNO AO PROCESSAR LOTE:', e);
        await responderSegura(client, chatId, '❌ Erro interno ao processar imagens: ' + e.message, replyToMsgId);
    }
}

function agendarAlbum(client, key, chatId, mediaMsg, replyToMsgId, extraCodes = []) {
    if (!pendingAlbumsByKey[key]) {
        pendingAlbumsByKey[key] = {
            chatId,
            replyToMsgId,
            mediaMsgs: [],
            extraCodes: new Set(),
            timer: null,
        };
    }

    const album = pendingAlbumsByKey[key];
    // Evita duplicar a mesma mensagem
    const mediaIdStr = mediaMsg ? extrairIdSerializado(mediaMsg.id) : '';
    if (mediaMsg && !album.mediaMsgs.some((m) => extrairIdSerializado(m.id) === mediaIdStr)) {
        album.mediaMsgs.push(mediaMsg);
    }
    for (const c of extraCodes) album.extraCodes.add(c);

    // Puxa fotos sem legenda que chegaram até 10s antes desta (caso o álbum chegue fora de ordem)
    if (recentMediaByKey[key]) {
        const agora = Date.now();
        for (const item of recentMediaByKey[key]) {
            const itemIdStr = extrairIdSerializado(item.msgObj.id);
            if ((agora - item.time) <= 10000 && !album.mediaMsgs.some((m) => extrairIdSerializado(m.id) === itemIdStr)) {
                album.mediaMsgs.push(item.msgObj);
            }
        }
        delete recentMediaByKey[key];
    }

    if (album.timer) clearTimeout(album.timer);
    album.timer = setTimeout(() => {
        const lotePronto = pendingAlbumsByKey[key];
        delete pendingAlbumsByKey[key];
        if (!lotePronto) return;
        enfileirarLote(
            client,
            lotePronto.chatId,
            lotePronto.replyToMsgId,
            lotePronto.mediaMsgs,
            Array.from(lotePronto.extraCodes)
        );
    }, TEMPO_ESPERA_ALBUM_MS);
}

// ==============================================================
// INICIALIZAÇÃO WPPCONNECT + EXPRESS
// ==============================================================
function iniciarWpp(jaLimpouSessao = false) {
    wppconnect.create({
        session: 'whatsapp_bot',
        headless: true,
        logQR: true,
        autoClose: 0,
        puppeteerOptions: {
            executablePath: 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
            headless: true,
            args: ['--no-sandbox', '--disable-setuid-sandbox', '--disable-gpu', '--disable-dev-shm-usage'],
        },
        catchQR: (base64Qr, asciiQR) => {
            console.log(asciiQR);
            console.log('📱 Escaneie o QR Code acima (ou abra whatsapp_bot/qrcode.png) com seu WhatsApp!');
            try {
                const b64 = String(base64Qr || '').replace(/^data:image\/png;base64,/, '');
                if (b64) fs.writeFileSync(path.join(__dirname, 'qrcode.png'), b64, 'base64');
            } catch (_) { }
        },
    }).then((client) => {
        start(client);
        startExpress(client);
        iniciarShopeeWorker();
    }).catch((error) => {
        const msgErr = String(error && error.message ? error.message : error);
        if (!jaLimpouSessao && /Phone not connected|Not Logged|Session Unpaired/i.test(msgErr)) {
            console.warn('⚠️ Sessão antiga do WhatsApp foi desconectada no celular. Limpando tokens e gerando novo QR Code...');
            try {
                fs.rmSync(path.join(__dirname, 'tokens', 'whatsapp_bot'), { recursive: true, force: true });
            } catch (_) { }
            setTimeout(() => iniciarWpp(true), 1500);
            return;
        }
        console.log('❌ Falha ao iniciar WppConnect:', error);
    });
}

iniciarWpp();

function start(client) {
    console.log('✅ Robô do WhatsApp conectado e ouvindo mensagens!');
    console.log(`🔒 Modo Teste PVD: ${MODO_TESTE_PVD ? 'ATIVO (somente ' + NUMEROS_TESTE_PVD.join(', ') + ')' : 'DESATIVADO (Produção)'}`);

    // Descobre o @lid oficial da própria conta assim que conectar
    if (client.page && typeof client.page.evaluate === 'function') {
        client.page.evaluate(() => {
            try {
                const lid = window.WPP?.conn?.getMyUserLid?.() || window.WPP?.whatsapp?.UserPrefs?.getMaybeMeLidUser?.();
                if (!lid) return null;
                return typeof lid === 'string' ? lid : (lid._serialized || (lid.user && lid.server ? `${lid.user}@${lid.server}` : null));
            } catch (_) {
                return null;
            }
        }).then((lid) => {
            if (lid && String(lid).includes('@lid')) {
                meuProprioLid = String(lid).trim();
                console.log(`🪪 Próprio LID detectado: ${meuProprioLid}`);
            }
        }).catch(() => { });

        // Lista todos os grupos (@g.us) no terminal para facilitar copiar os IDs
        setTimeout(() => {
            listarGruposWhatsApp(client).then((grupos) => {
                if (grupos && grupos.length > 0) {
                    console.log('\n📋 GRUPOS DO WHATSAPP (copie os IDs @g.us para GRUPOS_PERMITIDOS):');
                    for (const g of grupos) {
                        console.log(`   - ${g.nome}  ==>  '${g.id}',`);
                    }
                    console.log('');
                }
            }).catch(() => { });
        }, 4000);
    }

    client.onAnyMessage(async (msg) => {
        await processarMensagemRecebida(client, msg, 'onAnyMessage');
    });
}

async function buscarMensagemPorId(client, msgIdStr, chatId) {
    if (!msgIdStr) return null;
    try {
        const m = await client.getMessageById(msgIdStr);
        if (m) return m;
    } catch (_) { }
    try {
        if (chatId && typeof client.getMessages === 'function') {
            const recentes = await client.getMessages(chatId, { count: 15 });
            if (Array.isArray(recentes)) {
                const achou = recentes.find((m) => extrairIdSerializado(m && m.id) === msgIdStr);
                if (achou) return achou;
            }
        }
    } catch (_) { }
    return null;
}

function aguardarDescriptografiaCiphertext(client, msgIdStr, chatId) {
    if (!msgIdStr || ciphertextPendingIds.has(msgIdStr) || processedMsgIds.has(msgIdStr)) return;
    ciphertextPendingIds.add(msgIdStr);
    console.log(`[WPP] ⏳ Mensagem ciphertext em ${chatId} (${msgIdStr}) — aguardando descriptografia E2E do WhatsApp...`);

    (async () => {
        try {
            const atrasosMs = [1000, 1500, 1500, 2000, 2000, 2000, 2000, 2000, 2500, 2500, 3000, 3000];
            for (let i = 0; i < atrasosMs.length; i++) {
                await new Promise((r) => setTimeout(r, atrasosMs[i]));
                if (processedMsgIds.has(msgIdStr)) return;

                const msgAtualizada = await buscarMensagemPorId(client, msgIdStr, chatId);
                if (msgAtualizada && msgAtualizada.type && msgAtualizada.type !== 'ciphertext') {
                    console.log(`[WPP] 🔓 Mensagem descriptografada após ${i + 1} tentativa(s): type=${msgAtualizada.type} caption="${msgAtualizada.caption || ''}"`);
                    await processarMensagemRecebida(client, msgAtualizada, 'ciphertext_poller');
                    return;
                }
            }
            console.warn(`[WPP] ⚠️ Mensagem ${msgIdStr} em ${chatId} permaneceu ciphertext após espera máxima.`);
        } catch (e) {
            console.warn(`[WPP] ⚠️ Erro ao aguardar descriptografia de ${msgIdStr}:`, e.message || e);
        } finally {
            ciphertextPendingIds.delete(msgIdStr);
        }
    })();
}

async function processarMensagemRecebida(client, msg, origem = 'onAnyMessage') {
    try {
        if (!msg) return;
        const msgIdStr = extrairIdSerializado(msg.id);
        if (msgIdStr && sentByBotIds.has(msgIdStr)) return;

        const chatId = obterChatDestino(msg);
        if (!chatAutorizado(msg, chatId)) return;

        // Mensagem de grupo ainda sendo descriptografada pelo WhatsApp Web (E2EE sender key):
        // NÃO marcar em processedMsgIds! Aguarda a descriptografia via reemissão ou polling.
        if (msg.type === 'ciphertext') {
            aguardarDescriptografiaCiphertext(client, msgIdStr, chatId);
            return;
        }

        // Ignora envelopes/notificações sem conteúdo acionável (evita poluir o dedup)
        const tiposIgnorados = new Set(['album', 'revoked', 'protocol', 'gp2', 'notification_template', 'e2e_notification']);
        if (tiposIgnorados.has(msg.type)) return;

        if (msgIdStr && processedMsgIds.has(msgIdStr)) return;
        if (msgIdStr) {
            processedMsgIds.add(msgIdStr);
            if (processedMsgIds.size > 2000) {
                const primeiro = processedMsgIds.values().next().value;
                if (primeiro) processedMsgIds.delete(primeiro);
            }
        }

        const autorStr = extrairIdSerializado(msg.author) || extrairIdSerializado(msg.from) || 'self';
        const senderKey = `${chatId}::${autorStr}`;
        const msgText = (msg.type === 'chat') ? (msg.body || '') : (msg.caption || '');

        // Ignora respostas enviadas pelo próprio robô para nunca dar loop
        if (msg.fromMe && REGEX_RESPOSTA_BOT.test(msgText.trim())) return;

        const temGatilhoAt = REGEX_GATILHO_AT.test(msgText);
        const codigosTexto = extrairCodigosBR(msgText);

        const snippetBody = (msg.body && msg.body.length > 50) ? '[MIDIA/BASE64]' : (msg.body || '');
        console.log(`[WPP] (${origem}) chat=${chatId} fromMe=${Boolean(msg.fromMe)} type=${msg.type} caption="${msg.caption || ''}" body="${snippetBody}"`);

        const replyId = msgIdStr || msg.id;

        // 1. Chegou uma FOTO
        if (ehMidiaImagem(msg)) {
            limparFotosAntigas(senderKey);

            // Se já existe um álbum aguardando mais fotos desse remetente (mesma leva de fotos enviadas juntas!)
            if (pendingAlbumsByKey[senderKey] && !temGatilhoAt) {
                agendarAlbum(client, senderKey, chatId, msg, pendingAlbumsByKey[senderKey].replyToMsgId);
                return;
            }

            // Se a foto já veio com a legenda gatilho (ex: "AT", "#AT", "Confere", "teste_at")
            // ou se o remetente acabou de enviar "AT"/"Confere" segundos antes
            const gatilhoRecente = pendingTriggerByKey[senderKey];
            if (temGatilhoAt || gatilhoRecente) {
                delete pendingTriggerByKey[senderKey];
                agendarAlbum(client, senderKey, chatId, msg, replyId, codigosTexto);
                return;
            }

            // Foto sem legenda: guarda no buffer recente caso venha outra foto com legenda ou texto "AT" logo em seguida
            if (!recentMediaByKey[senderKey]) recentMediaByKey[senderKey] = [];
            recentMediaByKey[senderKey].push({ msgObj: msg, time: Date.now() });
            return;
        }

        // 2. Chegou mensagem de TEXTO
        if (msg.type === 'chat') {
            limparFotosAntigas(senderKey);

            // 2A. Texto COM o gatilho ("AT", "#AT", "Confere", "teste_at")
            if (temGatilhoAt) {
                // Respondeu marcando uma mensagem específica (foto OU texto com código BR)
                if (msg.quotedMsgId) {
                    const quotedMsg = await client.getMessageById(msg.quotedMsgId);
                    if (quotedMsg) {
                        const quotedCodes = extrairCodigosBR(quotedMsg.body || quotedMsg.caption || '');
                        const todosCodigos = [...new Set([...codigosTexto, ...quotedCodes])];
                        if (ehMidiaImagem(quotedMsg)) {
                            delete pendingTriggerByKey[senderKey];
                            enfileirarLote(client, chatId, replyId, [quotedMsg], todosCodigos);
                            return;
                        }
                        if (todosCodigos.length > 0) {
                            delete pendingTriggerByKey[senderKey];
                            enfileirarLote(client, chatId, replyId, [], todosCodigos);
                            return;
                        }
                    }
                }

                // Puxa fotos E códigos BR enviados sem gatilho nos últimos 2 minutos pelo mesmo remetente
                const fotosRecentes = (recentMediaByKey[senderKey] || []).map((i) => i.msgObj);
                const codigosRecentes = (recentCodesByKey[senderKey] || []).map((i) => i.code);
                delete recentMediaByKey[senderKey];
                delete recentCodesByKey[senderKey];

                const todosCodigos = [...new Set([...codigosRecentes, ...codigosTexto])];

                if (fotosRecentes.length > 0 || todosCodigos.length > 0) {
                    delete pendingTriggerByKey[senderKey];
                    enfileirarLote(client, chatId, replyId, fotosRecentes, todosCodigos);
                } else {
                    // Mandou só "AT" / "Confere" primeiro — aguarda até 25s pela foto ou código BR logo em seguida
                    pendingTriggerByKey[senderKey] = { time: Date.now(), replyId };
                }
                return;
            }

            // 2B. Texto SEM gatilho, mas contendo código(s) BR... (ex: mandou o BR numa msg e vai mandar "Confere"/"At" na próxima)
            if (codigosTexto.length > 0) {
                if (pendingTriggerByKey[senderKey]) {
                    delete pendingTriggerByKey[senderKey];
                    enfileirarLote(client, chatId, replyId, [], codigosTexto);
                    return;
                }
                if (!recentCodesByKey[senderKey]) recentCodesByKey[senderKey] = [];
                const agora = Date.now();
                for (const cod of codigosTexto) {
                    if (!recentCodesByKey[senderKey].some((item) => item.code === cod)) {
                        recentCodesByKey[senderKey].push({ code: cod, time: agora });
                    }
                }
            }
        }
    } catch (e) {
        console.error('Error handling message', e);
    }
}

function registrarMensagemEnviada(sent) {
    if (!sent || !sent.id) return;
    const idStr = typeof sent.id === 'string' ? sent.id : (sent.id._serialized || '');
    if (idStr) sentByBotIds.add(idStr);
}

function extrairIdSerializado(obj) {
    if (!obj) return '';
    if (typeof obj === 'string') return obj.trim();
    if (typeof obj._serialized === 'string') return obj._serialized.trim();
    if (obj.user && obj.server) return `${obj.user}@${obj.server}`;
    return '';
}

function gerarVariantesTelefoneBR(chatId) {
    const out = [];
    const limpo = String(chatId || '').trim();
    if (!limpo) return out;
    if (limpo.endsWith('@lid') || limpo.endsWith('@g.us')) {
        out.push(limpo);
        return out;
    }
    const digitos = extrairDigitos(limpo);
    if (!digitos) {
        out.push(limpo);
        return out;
    }
    out.push(`${digitos}@c.us`);
    // Brasil: 55 + DDD (2) + 9 + 8 dígitos (13 dígitos) <-> sem o 9 (12 dígitos)
    if (digitos.startsWith('55') && digitos.length === 13 && digitos[4] === '9') {
        out.push(`${digitos.slice(0, 4)}${digitos.slice(5)}@c.us`);
    } else if (digitos.startsWith('55') && digitos.length === 12) {
        out.push(`${digitos.slice(0, 4)}9${digitos.slice(4)}@c.us`);
    }
    return [...new Set(out)];
}

async function resolverChatDestino(client, chatIdSolicitado) {
    if (chatIdSolicitado && String(chatIdSolicitado).trim()) {
        const limpo = String(chatIdSolicitado).trim();
        return limpo.includes('@') ? limpo : `${extrairDigitos(limpo)}@c.us`;
    }
    const envDestino = String(process.env.WHATSAPP_DESTINO_ACAREACAO || '').trim();
    if (envDestino) {
        return envDestino.includes('@') ? envDestino : `${extrairDigitos(envDestino)}@c.us`;
    }
    if (meuProprioLid) return meuProprioLid;
    try {
        if (typeof client.getWid === 'function') {
            const wid = extrairIdSerializado(await client.getWid());
            if (wid && wid.includes('@')) return wid;
        }
    } catch (_) { }
    return `${NUMEROS_TESTE_PVD[0]}@c.us`;
}

async function resolverCandidatosDestino(client, destinoPrincipal) {
    const candidatos = [];
    const add = (id) => {
        const s = extrairIdSerializado(id);
        if (s && s.includes('@') && !candidatos.includes(s)) candidatos.push(s);
    };

    // 0. Se já descobrimos um LID/WID que funcionou antes para este destino, tenta ele primeiro
    const emCache = resolvedDestinoCache.get(destinoPrincipal);
    if (emCache) add(emCache);

    const ehProprioNumero = ehNumeroTeste(destinoPrincipal);
    const variantes = gerarVariantesTelefoneBR(destinoPrincipal);

    // 1. Se for o próprio número de teste/PVD, lê direto o LID oficial do WhatsApp Web (WPP.conn.getMyUserLid)
    if (ehProprioNumero) {
        if (meuProprioLid) add(meuProprioLid);
        if (client.page && typeof client.page.evaluate === 'function') {
            try {
                const meuInfo = await client.page.evaluate(() => {
                    const out = [];
                    const pushWid = (w) => {
                        if (!w) return;
                        const s = typeof w === 'string' ? w : (w._serialized || (w.user && w.server ? `${w.user}@${w.server}` : ''));
                        if (s && String(s).includes('@')) out.push(String(s).trim());
                    };
                    try { if (window.WPP?.conn?.getMyUserLid) pushWid(window.WPP.conn.getMyUserLid()); } catch (_) { }
                    try { if (window.WPP?.conn?.getMyUserId) pushWid(window.WPP.conn.getMyUserId()); } catch (_) { }
                    try { if (window.WPP?.conn?.getMyUserWid) pushWid(window.WPP.conn.getMyUserWid()); } catch (_) { }
                    try {
                        const up = window.WPP?.whatsapp?.UserPrefs;
                        if (up?.getMaybeMeLidUser) pushWid(up.getMaybeMeLidUser());
                        if (up?.getMaybeMePnUser) pushWid(up.getMaybeMePnUser());
                    } catch (_) { }
                    return [...new Set(out)];
                });
                for (const idMeu of (meuInfo || [])) {
                    if (idMeu.endsWith('@lid')) {
                        meuProprioLid = idMeu;
                        add(idMeu);
                    } else {
                        variantes.push(idMeu);
                    }
                }
            } catch (_) { }
        }
        try {
            if (typeof client.getWid === 'function') {
                const wid = extrairIdSerializado(await client.getWid());
                if (wid && wid.includes('@')) {
                    variantes.push(wid);
                }
            }
        } catch (_) { }
    }

    // 2. Para cada variante (com e sem 9º dígito), resolve status e LID oficial no WhatsApp Web
    const variantesUnicas = [...new Set(variantes)];
    for (const v of variantesUnicas) {
        if (v.endsWith('@lid') || v.endsWith('@g.us')) {
            add(v);
            continue;
        }
        if (client.page && typeof client.page.evaluate === 'function') {
            try {
                const lidsEncontrados = await client.page.evaluate(async (alvo) => {
                    const out = [];
                    const pushWid = (w) => {
                        if (!w) return;
                        const s = typeof w === 'string' ? w : (w._serialized || (w.user && w.server ? `${w.user}@${w.server}` : ''));
                        if (s && String(s).includes('@')) out.push(String(s).trim());
                    };
                    try {
                        if (window.WPP?.contact?.getPnLidEntry) {
                            const entry = await window.WPP.contact.getPnLidEntry(alvo);
                            if (entry) {
                                pushWid(entry.lid);
                                pushWid(entry.phoneNumber);
                            }
                        }
                    } catch (_) { }
                    try {
                        if (window.WPP?.contact?.queryWidExists) {
                            const q = await window.WPP.contact.queryWidExists(alvo);
                            if (q) {
                                pushWid(q.lid);
                                pushWid(q.wid);
                            }
                        }
                    } catch (_) { }
                    return [...new Set(out)];
                }, v);
                for (const idRes of (lidsEncontrados || [])) add(idRes);
            } catch (_) { }
        }
        add(v);
    }

    // Prioriza @lid antes de @c.us (WhatsApp Web 2.3000+ exige LID quando o usuário já migrou)
    candidatos.sort((a, b) => {
        const score = (x) => (x === emCache ? 0 : x === meuProprioLid ? 1 : x.endsWith('@lid') ? 2 : 3);
        return score(a) - score(b);
    });

    console.log(`🔎 [WhatsApp] Candidatos resolvidos para ${destinoPrincipal}:`, candidatos);
    return candidatos;
}

async function enviarComFallbackDestino(client, destinoPrincipal, fnEnvio) {
    const candidatos = await resolverCandidatosDestino(client, destinoPrincipal);
    let ultimoErro = null;

    for (const cand of candidatos) {
        try {
            const sent = await fnEnvio(cand);
            resolvedDestinoCache.set(destinoPrincipal, cand);
            if (cand !== destinoPrincipal) {
                console.log(`🔁 [WhatsApp] Destino resolvido: ${destinoPrincipal} -> ${cand}`);
            }
            return { destino: cand, sent };
        } catch (err) {
            ultimoErro = err;
            console.warn(`⚠️ Falha ao enviar para ${cand}: ${err.message}`);
        }
    }

    throw ultimoErro || new Error(`Não foi possível resolver destino válido para ${destinoPrincipal}`);
}

async function buscarContatosWhatsApp(client, termo, limite = 8) {
    const qRaw = String(termo || '').trim();
    if (!qRaw || !client.page || typeof client.page.evaluate !== 'function') return [];

    const resultados = await client.page.evaluate(async ({ query, maxItens, proprioLid }) => {
        const norm = (s) => String(s || '')
            .normalize('NFD')
            .replace(/[\u0300-\u036f]/g, '')
            .toLowerCase()
            .replace(/\s+/g, ' ')
            .trim();
        const digitos = (s) => String(s || '').replace(/\D/g, '');
        const getSer = (w) => {
            if (!w) return '';
            if (typeof w === 'string') return w.trim();
            if (typeof w._serialized === 'string') return w._serialized.trim();
            if (w.user && w.server) return `${w.user}@${w.server}`;
            return '';
        };

        const qNorm = norm(query);
        const qDig = digitos(query);
        const palavras = qNorm.split(' ').filter((p) => p.length >= 2);
        const mapa = new Map();

        const registrar = (cid, nome, isSaved, isMe) => {
            if (!cid || !cid.includes('@')) return;
            if (cid.endsWith('@g.us') || cid.endsWith('@newsletter') || cid.endsWith('@broadcast')) return;
            if (isMe || (proprioLid && cid === proprioLid)) return;
            const nomeLimpo = String(nome || '').trim();
            const existente = mapa.get(cid);
            if (!existente) {
                mapa.set(cid, { chatId: cid, nome: nomeLimpo, isSaved: Boolean(isSaved) });
            } else {
                if ((!existente.nome || (!existente.isSaved && isSaved)) && nomeLimpo) {
                    existente.nome = nomeLimpo;
                    existente.isSaved = Boolean(isSaved);
                }
            }
        };

        try {
            if (window.WPP?.contact?.list) {
                const contacts = await window.WPP.contact.list();
                for (const c of (contacts || [])) {
                    const cid = getSer(c && c.id);
                    const nome = c?.name || c?.shortName || c?.verifiedName || c?.pushname || c?.formattedName || '';
                    registrar(cid, nome, Boolean(c?.name || c?.isMyContact), Boolean(c?.isMe));
                }
            }
        } catch (_) { }

        try {
            if (window.WPP?.chat?.list) {
                const chats = await window.WPP.chat.list({ onlyUsers: true });
                for (const ch of (chats || [])) {
                    const cid = getSer(ch && ch.id);
                    const nome = ch?.name || ch?.contact?.name || ch?.contact?.shortName || ch?.contact?.pushname || ch?.formattedTitle || '';
                    registrar(cid, nome, Boolean(ch?.contact?.name || ch?.contact?.isMyContact), Boolean(ch?.isMe || ch?.contact?.isMe));
                }
            }
        } catch (_) { }

        const pontuados = [];
        for (const item of mapa.values()) {
            const nomeNorm = norm(item.nome);
            const telDig = item.chatId.endsWith('@c.us') ? digitos(item.chatId) : '';
            let score = 0;

            if (qDig.length >= 4 && telDig && telDig.includes(qDig)) {
                score = Math.max(score, 95);
            }
            if (nomeNorm) {
                if (nomeNorm === qNorm) score = Math.max(score, 120);
                else if (nomeNorm.startsWith(qNorm)) score = Math.max(score, 100);
                else if (nomeNorm.includes(qNorm)) score = Math.max(score, 85);
                else if (palavras.length > 0) {
                    const todasBatem = palavras.every((p) => nomeNorm.includes(p));
                    if (todasBatem) score = Math.max(score, 90);
                    else if (nomeNorm.startsWith(palavras[0])) score = Math.max(score, 70);
                    else if (nomeNorm.includes(palavras[0])) score = Math.max(score, 55);
                }
            }

            if (score > 0) {
                if (item.isSaved) score += 10;
                pontuados.push({ ...item, telefone: telDig, score });
            }
        }

        pontuados.sort((a, b) => b.score - a.score || a.nome.localeCompare(b.nome));
        const top = pontuados.slice(0, maxItens * 2);

        // Enriquece telefone / deduplica @lid + @c.us da mesma pessoa nos top resultados
        const finais = [];
        const vistosChave = new Set();
        for (const it of top) {
            let tel = it.telefone;
            let chatPreferido = it.chatId;
            try {
                if (window.WPP?.contact?.getPnLidEntry) {
                    const entry = await window.WPP.contact.getPnLidEntry(it.chatId);
                    if (entry) {
                        const lidSer = getSer(entry.lid);
                        const pnSer = getSer(entry.phoneNumber);
                        if (pnSer) tel = digitos(pnSer);
                        if (lidSer && lidSer.endsWith('@lid')) chatPreferido = lidSer;
                    }
                }
            } catch (_) { }

            const chaveDedup = tel ? `tel:${tel.slice(-8)}` : `id:${chatPreferido}`;
            if (vistosChave.has(chaveDedup)) continue;
            vistosChave.add(chaveDedup);

            finais.push({
                nome: it.nome || tel || chatPreferido,
                telefone: tel,
                chatId: chatPreferido,
            });
            if (finais.length >= maxItens) break;
        }

        return finais;
    }, { query: qRaw, maxItens: limite, proprioLid: meuProprioLid });

    return resultados || [];
}

async function listarGruposWhatsApp(client) {
    if (!client.page || typeof client.page.evaluate !== 'function') return [];
    const grupos = await client.page.evaluate(async () => {
        const out = [];
        try {
            if (window.WPP?.chat?.list) {
                const chats = await window.WPP.chat.list({ onlyGroups: true });
                for (const ch of (chats || [])) {
                    const id = ch?.id?._serialized || (ch?.id?.user && ch?.id?.server ? `${ch.id.user}@${ch.id.server}` : '');
                    if (!id || !id.endsWith('@g.us')) continue;
                    const nome = String(ch?.name || ch?.formattedTitle || ch?.contact?.name || '(Sem nome)').trim();
                    out.push({ nome, id });
                }
            }
        } catch (_) { }
        out.sort((a, b) => a.nome.localeCompare(b.nome));
        return out;
    });
    return grupos || [];
}

function startExpress(client) {
    app.get('/health', (_req, res) => {
        res.json({ ok: true });
    });

    app.get('/grupos', async (_req, res) => {
        try {
            const grupos = await listarGruposWhatsApp(client);
            res.json({ success: true, total: grupos.length, grupos });
        } catch (error) {
            res.status(500).json({ success: false, error: error.message, grupos: [] });
        }
    });

    app.get('/buscar_contato', async (req, res) => {
        try {
            const q = String(req.query.q || '').trim();
            const limite = Math.min(12, Math.max(1, parseInt(req.query.limit || '8', 10) || 8));
            if (!q) return res.json({ success: true, contatos: [] });
            const contatos = await buscarContatosWhatsApp(client, q, limite);
            res.json({ success: true, contatos });
        } catch (error) {
            console.error('❌ Erro em /buscar_contato:', error);
            res.status(500).json({ success: false, error: error.message, contatos: [] });
        }
    });

    app.post('/send_message', async (req, res) => {
        try {
            const { chatId, message } = req.body;
            if (!message) return res.status(400).json({ error: 'message e obrigatorio' });
            const destino = await resolverChatDestino(client, chatId);
            const { sent } = await enviarComFallbackDestino(client, destino, (dest) => client.sendText(dest, message));
            registrarMensagemEnviada(sent);
            res.json({ success: true });
        } catch (error) {
            res.status(500).json({ success: false, error: error.message });
        }
    });

    app.post('/send_image', async (req, res) => {
        try {
            const { chatId, imagePath, caption } = req.body;
            if (!imagePath) return res.status(400).json({ error: 'imagePath e obrigatorio' });
            const destino = await resolverChatDestino(client, chatId);
            const nomeArq = path.basename(imagePath) || 'image.png';
            const { sent } = await enviarComFallbackDestino(
                client,
                destino,
                (dest) => client.sendImage(dest, imagePath, nomeArq, caption || '')
            );
            registrarMensagemEnviada(sent);
            res.json({ success: true });
        } catch (error) {
            res.status(500).json({ success: false, error: error.message });
        }
    });

    app.post('/send_acareacao', async (req, res) => {
        try {
            const { chatId, message, images } = req.body || {};
            const listaImgs = Array.isArray(images) ? images : [];
            if (!message && listaImgs.length === 0) {
                return res.status(400).json({ success: false, error: 'message ou images sao obrigatorios' });
            }

            let destino = await resolverChatDestino(client, chatId);
            let fotosEnviadas = 0;

            for (const item of listaImgs) {
                const imgPath = typeof item === 'string' ? item : (item && item.path);
                const imgCaption = (typeof item === 'object' && item && item.caption) ? String(item.caption) : '';
                if (!imgPath || !fs.existsSync(imgPath)) continue;

                const nomeArq = path.basename(imgPath) || 'comprovante.png';
                const resultado = await enviarComFallbackDestino(
                    client,
                    destino,
                    (dest) => client.sendImage(dest, imgPath, nomeArq, imgCaption)
                );
                destino = resultado.destino;
                registrarMensagemEnviada(resultado.sent);
                fotosEnviadas += 1;
                await new Promise((r) => setTimeout(r, 600));
            }

            if (message) {
                const resultadoTxt = await enviarComFallbackDestino(
                    client,
                    destino,
                    (dest) => client.sendText(dest, String(message))
                );
                destino = resultadoTxt.destino;
                registrarMensagemEnviada(resultadoTxt.sent);
            }

            console.log(`📤 [Acareação -> WhatsApp] Enviado para ${destino} (${fotosEnviadas} foto(s) + texto)`);
            res.json({ success: true, destino, fotos_enviadas: fotosEnviadas });
        } catch (error) {
            console.error('❌ Erro em /send_acareacao:', error);
            res.status(500).json({ success: false, error: error.message });
        }
    });

    app.listen(3001, () => {
        console.log('✅ API Express rodando na porta 3001 (WhatsApp Bot API)');
    });
}
