const wppconnect = require('@wppconnect-team/wppconnect');
const { execFile } = require('child_process');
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
const MODO_TESTE_PVD = true;

// Seu número no formato 55+DDD+Número (com e sem o 9º dígito para garantir compatibilidade)
const NUMEROS_TESTE_PVD = ['5531971463005', '553171463005'];

// Quando liberar para os grupos, adicione os IDs '@g.us' aqui e mude MODO_TESTE_PVD para false
const GRUPOS_PERMITIDOS = [
    // '120363142128658382@g.us',
];

// Tempo que o bot aguarda para juntar todas as fotos de um mesmo álbum (enviadas em conjunto)
const TEMPO_ESPERA_ALBUM_MS = 4500;

// Janela (em ms) para fotos enviadas sem legenda antes do motorista digitar "AT"
const JANELA_FOTOS_RECENTES_MS = 120000;

// Palavra-gatilho padronizada: aceita "AT", "#AT", "Pedir AT", "teste_at"
const REGEX_GATILHO_AT = /(?:^|[\s\n])(#?at|teste_at)(?:$|[\s\n.,!?:;-])/i;

// Prefixo das próprias respostas do bot (evita loop infinito ao testar no próprio privado)
const REGEX_RESPOSTA_BOT = /^(AT20\d{6}[A-Z0-9]{2,16}$|📦 \*Verificação Shopee|✅ `BR|🚚 `BR|↩️ `BR|⚠️ `BR|⛔ `BR|❌ \*Foto|❌ Erro no robô|🔒 \*Sessão da Shopee|🚨 \*Acareação|✍️ Assinatura —|📸 Foto da Baixa —|📸 Comprovante —)/;

const PYTHON_PATH = 'C:\\bots\\venv\\Scripts\\python.exe';
const SCRIPT_PATH = 'C:\\bots\\shopee_at_automator.py';

// ==============================================================
// ESTADO EM MEMÓRIA (ÁLBUNS + FILA SEQUENCIAL)
// ==============================================================
const recentMediaByKey = {};    // key -> [{ msgObj, time }]
const pendingAlbumsByKey = {};  // key -> { chatId, replyToMsgId, mediaMsgs: [], extraCodes: Set, timer }
const sentByBotIds = new Set(); // evita loop em mensagens enviadas pelo próprio bot
const resolvedDestinoCache = new Map(); // cache de destino resolvido (ex: 5531971463005@c.us -> 278842648350765@lid)
let ultimoChatPvdConhecido = null;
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
    return msg.fromMe ? (msg.to || msg.chatId || msg.from) : (msg.from || msg.chatId);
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
        // Aceita seu número (recebido ou enviado para si mesmo no privado)
        return ehNumeroTeste(chatId) || ehNumeroTeste(msg.from) || ehNumeroTeste(msg.to) || ehNumeroTeste(msg.author);
    }

    if (isGroup) {
        if (GRUPOS_PERMITIDOS.length === 0) return true;
        return GRUPOS_PERMITIDOS.includes(chatId);
    }
    return ehNumeroTeste(chatId) || ehNumeroTeste(msg.from) || ehNumeroTeste(msg.to);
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
    if (!recentMediaByKey[key]) return;
    recentMediaByKey[key] = recentMediaByKey[key].filter((item) => (agora - item.time) < JANELA_FOTOS_RECENTES_MS);
    if (recentMediaByKey[key].length === 0) {
        delete recentMediaByKey[key];
    }
}

function enfileirarLote(client, chatId, replyToMsgId, mediaMsgs, extraCodes = []) {
    processingQueue.push({ client, chatId, replyToMsgId, mediaMsgs, extraCodes });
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
                } catch (_) {}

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

        await new Promise((resolve) => {
            execFile(
                PYTHON_PATH,
                [SCRIPT_PATH, ...argumentos],
                { maxBuffer: 10 * 1024 * 1024 },
                async (error, stdout, stderr) => {
                    for (const fp of arquivosTemp) {
                        try {
                            if (fs.existsSync(fp)) fs.unlinkSync(fp);
                        } catch (_) {}
                    }

                    if (stderr && stderr.trim()) {
                        console.warn('[PYTHON STDERR]', stderr.trim());
                    }

                    let output = (stdout || '').trim();
                    console.log('[PYTHON RESPOSTA]', output || '(vazio)');
                    if (!output && error) {
                        output = '❌ Erro ao rodar script de AT: ' + error.message;
                    } else if (!output) {
                        output = '⚠️ O robô não retornou resultado. Tente novamente.';
                    }

                    const partes = output.split(/\r?\n---SEPARAR_MSG---\r?\n/).map((p) => p.trim()).filter(Boolean);
                    for (const parte of partes) {
                        await responderSegura(client, chatId, parte, replyToMsgId);
                    }
                    resolve();
                }
            );
        });
    } catch (e) {
        for (const fp of arquivosTemp) {
            try {
                if (fs.existsSync(fp)) fs.unlinkSync(fp);
            } catch (_) {}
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
    if (mediaMsg && !album.mediaMsgs.some((m) => m.id === mediaMsg.id)) {
        album.mediaMsgs.push(mediaMsg);
    }
    for (const c of extraCodes) album.extraCodes.add(c);

    // Puxa fotos sem legenda que chegaram até 10s antes desta (caso o álbum chegue fora de ordem)
    if (recentMediaByKey[key]) {
        const agora = Date.now();
        for (const item of recentMediaByKey[key]) {
            if ((agora - item.time) <= 10000 && !album.mediaMsgs.some((m) => m.id === item.msgObj.id)) {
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
        } catch (_) {}
    },
}).then((client) => {
    start(client);
    startExpress(client);
}).catch((error) => console.log('❌ Falha ao iniciar WppConnect:', error));

function start(client) {
    console.log('✅ Robô do WhatsApp conectado e ouvindo mensagens!');
    console.log(`🔒 Modo Teste PVD: ${MODO_TESTE_PVD ? 'ATIVO (somente ' + NUMEROS_TESTE_PVD.join(', ') + ')' : 'DESATIVADO (Produção)'}`);

    client.onAnyMessage(async (msg) => {
        try {
            const msgIdStr = typeof msg.id === 'string' ? msg.id : (msg.id && msg.id._serialized ? msg.id._serialized : '');
            if (msgIdStr && sentByBotIds.has(msgIdStr)) return;

            const chatId = obterChatDestino(msg);
            if (!chatAutorizado(msg, chatId)) return;
            if (chatId && !String(chatId).endsWith('@g.us') && (msg.fromMe || ehNumeroTeste(chatId) || ehNumeroTeste(msg.from) || ehNumeroTeste(msg.to))) {
                ultimoChatPvdConhecido = String(chatId);
            }

            const senderKey = `${chatId}::${msg.author || msg.from || 'self'}`;
            const msgText = (msg.type === 'chat') ? (msg.body || '') : (msg.caption || '');

            // Ignora respostas enviadas pelo próprio robô para nunca dar loop
            if (msg.fromMe && REGEX_RESPOSTA_BOT.test(msgText.trim())) return;

            const temGatilhoAt = REGEX_GATILHO_AT.test(msgText);
            const codigosTexto = extrairCodigosBR(msgText);

            const snippetBody = (msg.body && msg.body.length > 50) ? '[MIDIA/BASE64]' : (msg.body || '');
            console.log(`[WPP] chat=${chatId} fromMe=${Boolean(msg.fromMe)} type=${msg.type} caption="${msg.caption || ''}" body="${snippetBody}"`);

            // 1. Chegou uma FOTO
            if (ehMidiaImagem(msg)) {
                // Se já existe um álbum aguardando mais fotos desse remetente (mesma leva de fotos enviadas juntas!)
                if (pendingAlbumsByKey[senderKey] && !temGatilhoAt) {
                    agendarAlbum(client, senderKey, chatId, msg, pendingAlbumsByKey[senderKey].replyToMsgId);
                    return;
                }

                // Se a foto já veio com a legenda gatilho (ex: "AT" ou "#AT" ou "teste_at")
                if (temGatilhoAt) {
                    agendarAlbum(client, senderKey, chatId, msg, msg.id, codigosTexto);
                    return;
                }

                // Foto sem legenda: guarda no buffer recente caso venha outra foto com legenda ou texto "AT" logo em seguida
                limparFotosAntigas(senderKey);
                if (!recentMediaByKey[senderKey]) recentMediaByKey[senderKey] = [];
                recentMediaByKey[senderKey].push({ msgObj: msg, time: Date.now() });
                return;
            }

            // 2. Chegou mensagem de TEXTO com o gatilho ("AT", "#AT", "teste_at")
            if (msg.type === 'chat' && temGatilhoAt) {
                // 2A. Respondeu marcando uma foto específica
                if (msg.quotedMsgId) {
                    const quotedMsg = await client.getMessageById(msg.quotedMsgId);
                    if (quotedMsg && ehMidiaImagem(quotedMsg)) {
                        enfileirarLote(client, chatId, msg.id, [quotedMsg], codigosTexto);
                        return;
                    }
                }

                // 2B. Enviou 1 ou várias fotos sem legenda nos últimos 2 minutos e agora mandou "AT"
                limparFotosAntigas(senderKey);
                const fotosRecentes = (recentMediaByKey[senderKey] || []).map((i) => i.msgObj);
                delete recentMediaByKey[senderKey];

                if (fotosRecentes.length > 0 || codigosTexto.length > 0) {
                    enfileirarLote(client, chatId, msg.id, fotosRecentes, codigosTexto);
                }
            }
        } catch (e) {
            console.error('Error handling message', e);
        }
    });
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
    if (ultimoChatPvdConhecido) return ultimoChatPvdConhecido;
    try {
        if (typeof client.getWid === 'function') {
            const wid = extrairIdSerializado(await client.getWid());
            if (wid) return wid;
        }
    } catch (_) {}
    return `${NUMEROS_TESTE_PVD[0]}@c.us`;
}

async function resolverCandidatosDestino(client, destinoPrincipal) {
    const candidatos = [];
    const add = (id) => {
        const s = extrairIdSerializado(id);
        if (s && !candidatos.includes(s)) candidatos.push(s);
    };

    // 0. Se já descobrimos um LID/WID que funcionou antes para este destino, tenta ele primeiro
    const emCache = resolvedDestinoCache.get(destinoPrincipal);
    if (emCache) add(emCache);

    const ehProprioNumero = ehNumeroTeste(destinoPrincipal);
    const variantes = gerarVariantesTelefoneBR(destinoPrincipal);

    // 1. Se for o próprio número de teste/PVD, lê direto o LID oficial do WhatsApp Web (WPP.conn.getMyUserLid)
    if (ehProprioNumero) {
        if (ultimoChatPvdConhecido) add(ultimoChatPvdConhecido);
        if (client.page && typeof client.page.evaluate === 'function') {
            try {
                const meuInfo = await client.page.evaluate(() => {
                    const out = [];
                    const pushWid = (w) => {
                        if (!w) return;
                        const s = typeof w === 'string' ? w : (w._serialized || (w.user && w.server ? `${w.user}@${w.server}` : ''));
                        if (s) out.push(String(s).trim());
                    };
                    try { if (window.WPP?.conn?.getMyUserLid) pushWid(window.WPP.conn.getMyUserLid()); } catch (_) {}
                    try { if (window.WPP?.conn?.getMyUserId) pushWid(window.WPP.conn.getMyUserId()); } catch (_) {}
                    try { if (window.WPP?.conn?.getMyUserWid) pushWid(window.WPP.conn.getMyUserWid()); } catch (_) {}
                    try {
                        const up = window.WPP?.whatsapp?.UserPrefs;
                        if (up?.getMaybeMeLidUser) pushWid(up.getMaybeMeLidUser());
                        if (up?.getMaybeMePnUser) pushWid(up.getMaybeMePnUser());
                    } catch (_) {}
                    return [...new Set(out)];
                });
                for (const idMeu of (meuInfo || [])) {
                    if (idMeu.endsWith('@lid')) add(idMeu);
                    else variantes.push(idMeu);
                }
            } catch (_) {}
        }
        try {
            if (typeof client.getHostDevice === 'function') {
                const host = await client.getHostDevice();
                if (host) {
                    add(host.lid);
                    add(host.wid);
                    add(host.id);
                    if (host.phone && host.phone.wa_version) {
                        add(host.me);
                    }
                }
            }
        } catch (_) {}
        try {
            if (typeof client.getWid === 'function') {
                const wid = extrairIdSerializado(await client.getWid());
                if (wid) {
                    variantes.push(wid);
                    if (typeof client.getPnLidEntry === 'function') {
                        try {
                            const entry = await client.getPnLidEntry(wid);
                            if (entry) {
                                add(entry.lid);
                                add(entry.phoneNumber);
                            }
                        } catch (_) {}
                    }
                }
            }
        } catch (_) {}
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
                        if (s) out.push(String(s).trim());
                    };
                    try {
                        if (window.WPP?.contact?.getPnLidEntry) {
                            const entry = await window.WPP.contact.getPnLidEntry(alvo);
                            if (entry) {
                                pushWid(entry.lid);
                                pushWid(entry.phoneNumber);
                            }
                        }
                    } catch (_) {}
                    try {
                        if (window.WPP?.contact?.queryWidExists) {
                            const q = await window.WPP.contact.queryWidExists(alvo);
                            if (q) {
                                pushWid(q.lid);
                                pushWid(q.wid);
                                if (q.wid && window.WPP?.contact?.getPnLidEntry) {
                                    try {
                                        const e2 = await window.WPP.contact.getPnLidEntry(q.wid);
                                        if (e2) pushWid(e2.lid);
                                    } catch (_) {}
                                }
                            }
                        }
                    } catch (_) {}
                    return [...new Set(out)];
                }, v);
                for (const idRes of (lidsEncontrados || [])) add(idRes);
            } catch (_) {}
        }
        if (typeof client.getPnLidEntry === 'function') {
            try {
                const entry = await client.getPnLidEntry(v);
                if (entry) {
                    add(entry.lid);
                    add(entry.phoneNumber);
                }
            } catch (_) {}
        }
        if (typeof client.checkNumberStatus === 'function') {
            try {
                const st = await client.checkNumberStatus(v);
                const verifiedId = extrairIdSerializado(st && st.id);
                if (verifiedId) {
                    if (typeof client.getPnLidEntry === 'function') {
                        try {
                            const entry2 = await client.getPnLidEntry(verifiedId);
                            if (entry2 && entry2.lid) add(entry2.lid);
                        } catch (_) {}
                    }
                    add(verifiedId);
                }
            } catch (_) {}
        }
        add(v);
    }

    // 3. Fallback extra: busca o chat do próprio número na lista de conversas abertas
    if (ehProprioNumero && typeof client.listChats === 'function') {
        try {
            const chats = await client.listChats({ onlyUsers: true });
            for (const c of (chats || [])) {
                const cid = extrairIdSerializado(c && c.id);
                if (cid && (ehNumeroTeste(cid) || (c.contact && c.contact.isMe) || c.isMe)) {
                    add(cid);
                }
            }
        } catch (_) {}
    }

    // Prioriza @lid antes de @c.us (WhatsApp Web 2.3000+ exige LID quando o usuário já migrou)
    candidatos.sort((a, b) => {
        const score = (x) => (x === emCache ? 0 : x.endsWith('@lid') ? 1 : 2);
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

function startExpress(client) {
    app.get('/health', (_req, res) => {
        res.json({ ok: true });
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
