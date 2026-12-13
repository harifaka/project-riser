const app = {
    selectedRepos: new Set(),
    selectedChats: new Set(),
    SYNC_SCOPES: ['public', 'private', 'organizations', 'shared'],
    tags: [],
    confidence: 70,
    assignTarget: 'repos',
    repoMap: {},
    linkRepoId: null,
    linkRenderSignature: null,
    linkListBound: false,
    exportHandles: { ChatGPT: null, Gemini: null },
    currentTab: 'repos',
    init() {
        const urlField = document.getElementById('ollamaUrl');
        const savedUrl = localStorage.getItem('ollamaUrl');
        urlField.value = savedUrl || '';
        document.getElementById('ghToken').value = localStorage.getItem('ghToken') || '';
        document.getElementById('cacheSlider').value = localStorage.getItem('cacheSize') || 5;
        document.getElementById('cacheVal').innerText = document.getElementById('cacheSlider').value;
        urlField.addEventListener('change', () => this.refreshOllamaModels());
        urlField.addEventListener('blur', () => this.refreshOllamaModels());
        this.resolveOllamaUrl();
        this.restoreDirectoryHandles();
        this.listChatFiles();
        this.setLoading(true);
        this.loadSettings();
        this.bootstrap().then(() => {
            this.hydrateSnapshot();
            this.pollData();
        });
        setInterval(() => {
            if (this.currentTab === 'repos' || this.currentTab === 'laya') {
                this.pollData();
            } else {
                this.pollChats();
            }
        }, 3000);
        setInterval(() => this.pollJobs(), 3000);
    },
    async bootstrap() {
        try {
            const data = await this.fetchJson('/api/bootstrap');
            this.mode = data.mode || 'local';
            this.isSaas = data.is_saas === true;
            this.isAdmin = data.is_admin === true;
            this.authenticated = data.authenticated === true;
            this.userId = data.user_id ?? null;
            this.cacheScope = data.is_saas ? (data.user_id ? `user:${data.user_id}` : 'anon') : 'local';
            this.githubLogin = data.github_login || null;
            if (!this.isSaas) return data;
            this.applySaasMode(data);
            if (!data.authenticated) {
                document.getElementById('loginScreen').style.display = 'flex';
                document.getElementById('loginOauthNote').textContent = data.oauth_configured
                    ? ''
                    : 'GitHub OAuth is not configured on this server.';
                return data;
            }
            document.getElementById('loginScreen').style.display = 'none';
            return data;
        } catch (error) {
            console.warn('bootstrap failed', error);
            return null;
        }
    },
    applySaasMode(data) {
        // OAuth replaces the manual PAT in saas mode.
        const ghTokenGroup = document.getElementById('ghTokenGroup');
        if (ghTokenGroup) ghTokenGroup.style.display = 'none';
        const sessionBox = document.getElementById('sessionBox');
        if (sessionBox) {
            sessionBox.style.display = 'block';
            const userLabel = document.getElementById('sessionUser');
            userLabel.textContent = this.isAdmin
                ? 'signed in as administrator'
                : `signed in as ${this.githubLogin || 'GitHub user'}`;
            document.getElementById('sessionSignout').style.display = 'inline-block';
        }
        const adminButton = document.getElementById('settingsAdminButton');
        if (adminButton) adminButton.style.display = this.isAdmin ? 'block' : 'none';
    },
    setLoading(active) {
        const loader = document.getElementById('repoLoading');
        if (loader) loader.hidden = !active;
        const grid = document.getElementById('repoContainer');
        if (grid) grid.classList.toggle('is-loading', active);
        document.querySelectorAll('.stat-card strong').forEach(el => {
            el.classList.toggle('stat-loading', active);
        });
    },
    cacheKey() {
        const scope = this.cacheScope || (this.isSaas ? 'anon' : 'local');
        return `riser:dashboard:v1:${scope}`;
    },
    snapshotRepo(repo) {
        return {
            id: repo.id,
            name: repo.name,
            full_name: repo.full_name,
            status: repo.status,
            description: repo.description,
            tshirt: repo.tshirt,
            mood: repo.mood,
            tags: repo.tags || {},
            manual_tags: repo.manual_tags || [],
            linked_chats: (repo.linked_chats || []).map(link => ({
                chat_id: link.chat_id,
                fingerprint: link.fingerprint,
                score: link.score,
                reason: link.reason,
                title: link.title,
                pinned: link.pinned,
                available: link.available,
            })),
            days_abandoned: repo.days_abandoned,
            cache_hit: repo.cache_hit,
            analyzed_model: repo.analyzed_model,
            commit_sha: repo.commit_sha,
            content_hash: repo.content_hash,
            pushed_at: repo.pushed_at,
        };
    },
    saveSnapshot(stats, repos) {
        if (this.isSaas && !this.authenticated) return;
        try {
            const payload = {
                saved_at: Date.now(),
                dead_loc: stats.total_loc ?? 0,
                dead_repos: stats.abandoned_count ?? 0,
                repos: (repos || []).map(repo => this.snapshotRepo(repo)),
            };
            localStorage.setItem(this.cacheKey(), JSON.stringify(payload));
        } catch (error) {
            console.warn('Unable to save dashboard snapshot:', error);
        }
    },
    hydrateSnapshot() {
        if (this.isSaas && !this.authenticated) return false;
        let cached = null;
        try {
            cached = JSON.parse(localStorage.getItem(this.cacheKey()) || 'null');
        } catch (error) {
            cached = null;
        }
        if (!cached || !Array.isArray(cached.repos)) return false;
        document.getElementById('statLoc').innerText = cached.dead_loc ?? 0;
        document.getElementById('statDead').innerText = cached.dead_repos ?? 0;
        this.renderRepos(cached.repos, 'repoContainer');
        this.renderRepos(
            cached.repos.filter(repo => repo.status === 'ready' || Object.keys(repo.tags || {}).length),
            'layaContainer'
        );
        this.setLoading(false);
        return true;
    },
    clearSnapshot() {
        try {
            Object.keys(localStorage)
                .filter(key => key.startsWith('riser:dashboard:v1:'))
                .forEach(key => localStorage.removeItem(key));
        } catch (error) {
            console.warn('Unable to clear dashboard snapshot:', error);
        }
    },
    async fetchJson(url, options = {}) {
        const response = await fetch(url, options);
        const text = await response.text();
        if (!response.ok) {
            let message = 'Request failed.';
            try {
                const payload = JSON.parse(text);
                message = payload.error || payload.message || message;
            } catch (error) {
                const fallback = text.replace(/\s+/g, ' ').trim();
                if (fallback && fallback.length < 200) {
                    message = fallback;
                }
            }
            throw new Error(message);
        }
        if (!text.trim()) return {};
        try {
            return JSON.parse(text);
        } catch (error) {
            const snippet = text.replace(/\s+/g, ' ').trim().slice(0, 200);
            console.error('Non-JSON response from', url, snippet);
            throw new Error('The server returned a non-JSON response.');
        }
    },
    async restoreDirectoryHandles() {
        if (!('indexedDB' in window)) return;
        for (const kind of ['ChatGPT', 'Gemini']) {
            const handle = await this.getStoredDirectoryHandle(kind);
            if (!handle) continue;
            try {
                const permission = handle.queryPermission ? await handle.queryPermission({ mode: 'read' }) : 'granted';
                if (permission === 'granted' || permission === 'prompt') {
                    this.exportHandles[kind] = handle;
                }
            } catch (error) {
                console.warn(`Unable to restore directory permission for ${kind}:`, error);
            }
        }
    },
    async getStoredDirectoryHandle(kind) {
        if (!('indexedDB' in window)) return null;
        return new Promise(resolve => {
            const request = indexedDB.open('project-riser-directory-handles', 1);
            request.onupgradeneeded = () => {
                const db = request.result;
                if (!db.objectStoreNames.contains('handles')) {
                    db.createObjectStore('handles', { keyPath: 'kind' });
                }
            };
            request.onsuccess = () => {
                const db = request.result;
                const tx = db.transaction('handles', 'readonly');
                const store = tx.objectStore('handles');
                const query = store.get(kind);
                query.onsuccess = () => resolve(query.result ? query.result.handle : null);
                query.onerror = () => resolve(null);
            };
            request.onerror = () => resolve(null);
        });
    },
    async persistDirectoryHandle(kind, handle) {
        if (!handle || !('indexedDB' in window)) return;
        return new Promise((resolve, reject) => {
            const request = indexedDB.open('project-riser-directory-handles', 1);
            request.onupgradeneeded = () => {
                const db = request.result;
                if (!db.objectStoreNames.contains('handles')) {
                    db.createObjectStore('handles', { keyPath: 'kind' });
                }
            };
            request.onsuccess = () => {
                const db = request.result;
                const tx = db.transaction('handles', 'readwrite');
                const store = tx.objectStore('handles');
                store.put({ kind, handle });
                tx.oncomplete = () => resolve();
                tx.onerror = () => reject(tx.error || new Error('Unable to save directory handle.'));
            };
            request.onerror = () => reject(request.error || new Error('Unable to open the directory handle store.'));
        });
    },
    async requestDirectoryPermission(handle) {
        if (!handle || !handle.queryPermission) return true;
        try {
            const status = await handle.queryPermission({ mode: 'read' });
            if (status === 'granted') return true;
            if (status === 'denied') {
                alert('The browser denied access to that folder. Please re-select it and allow read permission.');
                return false;
            }
            const requested = await handle.requestPermission({ mode: 'read' });
            if (requested !== 'granted') {
                alert('Folder access was not granted. Please allow read access to continue.');
                return false;
            }
            return true;
        } catch (error) {
            return false;
        }
    },
    async browseExportFolder(kind) {
        if (!('showDirectoryPicker' in window)) {
            const inputId = kind === 'ChatGPT' ? 'chatUploadChatGPT' : 'chatUploadGemini';
            const input = document.getElementById(inputId);
            if (input) {
                input.click();
                return;
            }
            alert('This browser does not support the File System Access API. Please use Chrome, Edge, or another browser that supports showDirectoryPicker(), or upload the export files directly.');
            return;
        }
        const persisted = await this.getStoredDirectoryHandle(kind);
        if (persisted) {
            const hasAccess = await this.requestDirectoryPermission(persisted);
            if (hasAccess) {
                this.exportHandles[kind] = persisted;
                await this.processSelectedDirectory(kind, persisted);
                return;
            }
        }
        try {
            const handle = await window.showDirectoryPicker({ mode: 'read' });
            const granted = await this.requestDirectoryPermission(handle);
            if (!granted) return;
            await this.persistDirectoryHandle(kind, handle);
            this.exportHandles[kind] = handle;
            await this.processSelectedDirectory(kind, handle);
        } catch (error) {
            if (error && error.name !== 'AbortError') {
                console.error(error);
                alert('Folder access was cancelled or unavailable.');
            }
        }
    },
    async processSelectedDirectory(kind, folderHandle) {
        const conversations = await this.collectExportConversations(folderHandle, kind);
        if (!conversations.length) {
            document.getElementById('chatStatus').innerText = `⚠️ No ${kind} conversations were found in ${folderHandle.name}.`;
            return;
        }
        const payload = {
            source_type: kind,
            folder_name: folderHandle.name,
            ollama_url: localStorage.getItem('ollamaUrl') || 'http://localhost:11434',
            ollama_model: localStorage.getItem('ollamaModel') || 'llama3.1',
            chats: conversations,
        };
        document.getElementById('chatStatus').innerText = `⏳ Reading ${conversations.length} ${kind} conversations locally...`;
        try {
            const data = await this.fetchJson('/api/import_chat_directory', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            document.getElementById('chatStatus').innerText = `✅ Imported ${data.count} ${kind} conversations from ${folderHandle.name}.`;
            await this.listChatFiles();
            await this.pollChats();
        } catch (error) {
            document.getElementById('chatStatus').innerText = `⚠️ ${error.message || 'Unable to import the chat export.'}`;
        }
    },
    async collectExportConversations(folderHandle, kind) {
        const files = await this.listRelevantExportFiles(folderHandle, kind);
        const mediaFiles = await this.listMediaFiles(folderHandle);
        const conversations = [];
        for (const file of files) {
            try {
                const text = await this.readTextFromHandle(file.handle);
                const parsed = this.parseExportContent(kind, text, file.name);
                for (const item of parsed) {
                    const haystack = `${item.title || ''} ${item.text || ''}`.toLowerCase();
                    const relatedMedia = mediaFiles.filter(asset => asset.name && haystack.includes(asset.name.toLowerCase()));
                    const media = relatedMedia.slice(0, 8).map(asset => ({
                        path: asset.path,
                        filename: asset.name,
                        kind: asset.kind,
                        mimeType: asset.mimeType,
                    }));
                    conversations.push({
                        id: item.id || `${kind}-${file.name}-${Math.random().toString(16).slice(2)}`,
                        title: item.title || `${kind} Export`,
                        source: kind,
                        text: item.text || '',
                        messages: item.messages || [{ role: 'user', text: item.text || 'Imported chat' }],
                        summary: item.summary || '',
                        created_on: item.created_on || null,
                        closure_reason: item.closure_reason || null,
                        language: item.language || '',
                        tags: item.tags || {},
                        media: (item.media && item.media.length ? item.media : media).slice(0, 12),
                    });
                }
            } catch (error) {
                console.warn(`Unable to parse ${file.name}:`, error);
            }
        }
        return conversations;
    },
    async listRelevantExportFiles(folderHandle, kind) {
        const files = [];
        const stack = [folderHandle];
        while (stack.length) {
            const current = stack.pop();
            for await (const [name, entry] of current.entries()) {
                if (entry.kind === 'directory') {
                    stack.push(entry);
                    continue;
                }
                const lower = name.toLowerCase();
                const isRelevant = kind === 'ChatGPT'
                    ? lower.endsWith('.json') && (lower.includes('conversation') || lower.includes('chat') || lower.includes('export') || lower.includes('mapping') || lower.includes('message'))
                    : lower.endsWith('.html') || lower.endsWith('.json') || lower.endsWith('.txt');
                if (isRelevant) {
                    files.push({ name, handle: entry });
                }
            }
        }
        return files;
    },
    async listMediaFiles(folderHandle) {
        const media = [];
        const stack = [{ handle: folderHandle, path: '' }];
        while (stack.length) {
            const current = stack.pop();
            for await (const [name, entry] of current.handle.entries()) {
                const childPath = current.path ? `${current.path}/${name}` : name;
                if (entry.kind === 'directory') {
                    stack.push({ handle: entry, path: childPath });
                    continue;
                }
                const lower = name.toLowerCase();
                if (/\.(png|jpe?g|gif|webp|bmp|mp4|mov|webm|m4v|avi|mp3|wav|aac|dat)$/i.test(lower)) {
                    media.push({
                        name,
                        path: childPath,
                        kind: /\.(png|jpe?g|gif|webp|bmp)$/i.test(lower) ? 'image' : /\.(mp4|mov|webm|m4v|avi)$/i.test(lower) ? 'video' : /\.(mp3|wav|aac)$/i.test(lower) ? 'audio' : 'file',
                        mimeType: this.guessMimeType(lower),
                    });
                }
            }
        }
        return media;
    },
    guessMimeType(fileName) {
        const lower = String(fileName || '').toLowerCase();
        if (lower.endsWith('.png')) return 'image/png';
        if (lower.endsWith('.jpg') || lower.endsWith('.jpeg')) return 'image/jpeg';
        if (lower.endsWith('.gif')) return 'image/gif';
        if (lower.endsWith('.webp')) return 'image/webp';
        if (lower.endsWith('.mp4')) return 'video/mp4';
        if (lower.endsWith('.webm')) return 'video/webm';
        if (lower.endsWith('.mov')) return 'video/quicktime';
        if (lower.endsWith('.mp3')) return 'audio/mpeg';
        if (lower.endsWith('.wav')) return 'audio/wav';
        if (lower.endsWith('.dat')) return 'application/octet-stream';
        return 'application/octet-stream';
    },
    async readTextFromHandle(fileHandle) {
        const file = await fileHandle.getFile();
        return await file.text();
    },
    parseExportContent(kind, text, fileName) {
        if (!text) return [];
        const trimmed = text.trim();
        if (!trimmed) return [];
        try {
            const json = JSON.parse(trimmed);
            if (kind === 'ChatGPT') {
                return this.parseChatgptPayload(json, fileName);
            }
            return this.parseGeminiPayload(json, fileName);
        } catch (error) {
            if (kind === 'Gemini' && /<!doctype|<html|<body|<div|<p\b|<article|<section|<main/i.test(trimmed)) {
                return this.parseGeminiHtml(trimmed, fileName);
            }
            const safeText = trimmed.slice(0, 4000);
            return [{
                title: fileName.replace(/\.[^/.]+$/, '') || 'Imported Chat',
                source: kind,
                text: safeText,
                messages: [{ role: 'user', text: safeText }],
                created_on: null,
                closure_reason: null,
                tags: {},
            }];
        }
    },
    normalizeRole(value) {
        const text = String(value || '').toLowerCase();
        if (text.includes('assistant') || text.includes('model')) return 'assistant';
        if (text.includes('user') || text.includes('human')) return 'user';
        if (text.includes('system') || text.includes('tool') || text.includes('function')) return 'system';
        return '';
    },
    messageTextFromObject(message) {
        if (!message || typeof message !== 'object') return '';
        let content = message.content;
        if (content === undefined || content === null || content === '') {
            for (const key of ['text', 'parts', 'value', 'response', 'prompt', 'message']) {
                if (message[key] !== undefined && message[key] !== null && message[key] !== '') {
                    content = message[key];
                    break;
                }
            }
        }
        const pieces = [];
        const initial = this.collectTextFromValue(content || '');
        if (initial) pieces.push(initial);
        for (const extra of [message.text, message.value, message.response, message.prompt]) {
            if (typeof extra !== 'string') continue;
            const cleaned = extra.replace(/\r\n/g, '\n').replace(/[ \t]+/g, ' ').trim();
            if (cleaned && !pieces.includes(cleaned)) pieces.push(cleaned);
        }
        return pieces.join('\n').trim();
    },
    normalizeMessageList(rawMessages) {
        return (rawMessages || []).map(message => {
            if (!message || typeof message !== 'object') return null;
            const payload = message.message && typeof message.message === 'object' ? message.message : message;
            const author = payload.author || message.author || {};
            let role = this.normalizeRole(author.role || author.type || payload.role || message.role);
            if (role === 'system') return null;
            if (!role) role = 'user';
            const text = this.messageTextFromObject(payload);
            if (!text) return null;
            return { role, text, order: Number(payload.create_time || message.create_time || 0) };
        }).filter(Boolean);
    },
    chatGptMessagesFromMapping(payload) {
        const mapping = payload.mapping;
        if (!mapping || typeof mapping !== 'object') return [];
        let nodes;
        let fromChain = false;
        if (payload.current_node && mapping[payload.current_node]) {
            fromChain = true;
            const chain = [];
            const seen = new Set();
            let nodeId = payload.current_node;
            while (nodeId && mapping[nodeId] && !seen.has(nodeId)) {
                seen.add(nodeId);
                chain.push(mapping[nodeId]);
                nodeId = mapping[nodeId].parent;
            }
            nodes = chain.reverse();
        } else {
            nodes = Object.values(mapping);
        }
        const collected = [];
        nodes.forEach((node, index) => {
            if (!node || typeof node !== 'object') return;
            const message = node.message && typeof node.message === 'object' ? node.message : node;
            const author = message.author || node.author || {};
            let role = this.normalizeRole(author.role || author.type || message.role);
            if (role === 'system') return;
            if (!role) role = 'user';
            const text = this.messageTextFromObject(message);
            if (!text) return;
            collected.push({ role, text, order: Number(message.create_time || node.create_time || 0), index });
        });
        if (!fromChain) {
            collected.sort((left, right) => (left.order - right.order) || (left.index - right.index));
        }
        const messages = [];
        for (const item of collected) {
            if (messages.length && messages[messages.length - 1].role === item.role && messages[messages.length - 1].text === item.text) continue;
            messages.push({ role: item.role, text: item.text });
        }
        return messages;
    },
    parseChatgptPayload(data, fileName) {
        const results = [];
        const addConversation = entry => {
            if (!entry || !entry.text) return;
            const messages = Array.isArray(entry.messages) && entry.messages.length ? entry.messages : [{ role: 'user', text: entry.text }];
            const title = (entry.title || fileName || 'ChatGPT Export').replace(/\.[^/.]+$/, '');
            results.push({
                title,
                source: 'ChatGPT',
                text: entry.text,
                summary: entry.summary || '',
                messages,
                created_on: entry.created_on || null,
                closure_reason: entry.closure_reason || null,
                tags: entry.tags || {},
                media: entry.media || [],
            });
        };
        const walk = (node) => {
            if (!node || typeof node !== 'object') return;
            if (node.mapping && typeof node.mapping === 'object') {
                const messages = this.chatGptMessagesFromMapping(node);
                const assembled = messages.map(item => item.text).join('\n\n');
                if (assembled) {
                    addConversation({
                        title: node.title || 'ChatGPT Export',
                        text: assembled,
                        messages,
                        created_on: node.create_time || node.update_time || null,
                    });
                }
                return;
            }
            if (Array.isArray(node.messages)) {
                const messages = this.normalizeMessageList(node.messages).map(({ role, text }) => ({ role, text }));
                const assembled = messages.map(item => item.text).join('\n\n');
                if (assembled) {
                    addConversation({
                        title: node.title || 'ChatGPT Export',
                        text: assembled,
                        messages,
                        created_on: node.create_time || node.update_time || null,
                    });
                }
                return;
            }
            Object.values(node).forEach(child => {
                if (child && typeof child === 'object') walk(child);
            });
        };
        walk(data);
        if (results.length) return results;
        const fallbackText = this.collectTextFromValue(data);
        if (fallbackText) {
            return [{
                title: fileName || 'ChatGPT Export',
                source: 'ChatGPT',
                text: fallbackText,
                messages: [{ role: 'user', text: fallbackText }],
                created_on: null,
                closure_reason: null,
                tags: {},
            }];
        }
        return [];
    },
    parseGeminiPayload(data, fileName) {
        const results = [];
        const collectMatches = (node) => {
            if (!node || typeof node !== 'object') return;
            if (Array.isArray(node)) {
                node.forEach(item => collectMatches(item));
                return;
            }
            let rawMessages = null;
            for (const key of ['messages', 'turns', 'contents', 'history']) {
                if (Array.isArray(node[key])) {
                    rawMessages = node[key];
                    break;
                }
            }
            if (rawMessages) {
                const messageList = this.normalizeMessageList(rawMessages).map(({ role, text }) => ({ role, text }));
                if (messageList.length) {
                    const text = messageList.map(item => item.text).join('\n\n');
                    results.push({
                        title: node.title || node.name || fileName || 'Gemini Export',
                        source: 'Gemini',
                        text,
                        messages: messageList,
                        created_on: node.update_time || node.updateTime || node.timestamp || node.create_time || null,
                        tags: {},
                    });
                    return;
                }
            }
            Object.values(node).forEach(child => collectMatches(child));
        };
        collectMatches(data);
        if (results.length) return results;
        const fallbackText = this.collectTextFromValue(data);
        const label = String(fileName || '').toLowerCase();
        const looksConversation = Boolean(data && typeof data === 'object' && (data.title || data.name)) || /(conversation|chat|export|gemini)/.test(label);
        if (fallbackText && looksConversation) {
            return [{ title: fileName || 'Gemini Export', source: 'Gemini', text: fallbackText, messages: [{ role: 'user', text: fallbackText }], created_on: null, tags: {} }];
        }
        return [];
    },
    geminiMessageRole(node) {
        const hints = [
            node.tagName || '',
            node.getAttribute('data-message-author-role') || '',
            node.getAttribute('aria-label') || '',
            node.className && typeof node.className === 'string' ? node.className : '',
        ].join(' ').toLowerCase();
        if (/\b(assistant|model|response|bot)\b/.test(hints)) return 'assistant';
        if (/\b(user|query|prompt|human)\b/.test(hints)) return 'user';
        return '';
    },
    htmlDateFromDocument(doc) {
        const node = doc.querySelector('meta[property="article:published_time"], meta[name="date"], meta[name="created"], time[datetime]');
        if (!node) return null;
        const raw = (node.getAttribute('content') || node.getAttribute('datetime') || '').trim();
        if (!raw) return null;
        const parsed = new Date(raw);
        return Number.isNaN(parsed.getTime()) ? raw : parsed.toISOString().slice(0, 10);
    },
    parseGeminiHtml(html, fileName) {
        const parser = new DOMParser();
        const doc = parser.parseFromString(html, 'text/html');
        doc.querySelectorAll('h1, h2, h3, h4, h5, h6').forEach(heading => {
            if (/^(prompt|response|you said|gemini said|chatgpt said)$/i.test((heading.textContent || '').trim())) {
                heading.remove();
            }
        });
        const roleSelector = 'article, [data-message-author-role], .message, .chat-message, .msg, user-query, model-response, [class*="user-query"], [class*="model-response"]';
        const candidates = [...doc.querySelectorAll(roleSelector)];
        const roleBearing = candidates.filter(node => this.geminiMessageRole(node));
        let articleNodes;
        if (roleBearing.length) {
            articleNodes = roleBearing.filter(node => !roleBearing.some(other => other !== node && node.contains(other)));
        } else if (candidates.length) {
            articleNodes = candidates.filter(node => !node.querySelector(roleSelector));
        } else {
            articleNodes = [...doc.querySelectorAll('p, li, pre')];
        }
        const messages = [];
        articleNodes.forEach(node => {
            let text = this.collectTextFromValue(node.textContent || node.innerText || '');
            text = text.replace(/^(you said|gemini said|chatgpt said|prompt|response)\s*[:\-]\s*/i, '').trim();
            if (!text) return;
            const role = this.geminiMessageRole(node) || 'user';
            if (messages.length && messages[messages.length - 1].role === role) {
                messages[messages.length - 1].text = `${messages[messages.length - 1].text}\n${text}`.trim();
            } else {
                messages.push({ role, text });
            }
        });
        const title = (doc.title || '').trim();
        const createdOn = this.htmlDateFromDocument(doc);
        if (!messages.length) {
            const text = this.collectTextFromValue(doc.body?.textContent || html);
            return [{ title: title || fileName || 'Gemini Export', source: 'Gemini', text, messages: [{ role: 'user', text }], created_on: createdOn, tags: {} }];
        }
        const text = messages.map(item => item.text).join('\n\n');
        return [{ title: title || fileName || 'Gemini Export', source: 'Gemini', text, messages, created_on: createdOn, tags: {} }];
    },
    collectTextFromValue(value) {
        if (!value) return '';
        if (typeof value === 'string') {
            const cleaned = value.replace(/\r\n/g, '\n').replace(/[ \t]+/g, ' ').replace(/\n{3,}/g, '\n\n').trim();
            return cleaned ? cleaned : '';
        }
        if (Array.isArray(value)) {
            const pieces = value.map(item => this.collectTextFromValue(item)).filter(Boolean);
            return pieces.join('\n\n');
        }
        if (typeof value === 'object') {
            const textKeys = ['text', 'content', 'parts', 'value', 'message', 'response', 'prompt'];
            const items = [];
            for (const key of textKeys) {
                if (value[key]) {
                    const collected = this.collectTextFromValue(value[key]);
                    if (collected) items.push(collected);
                }
            }
            if (items.length) return items.join('\n\n');
            const nested = Object.values(value).map(item => this.collectTextFromValue(item)).filter(Boolean);
            return nested.join('\n\n');
        }
        return String(value).trim();
    },
    async loadChatMedia(chat) {
        const mediaList = Array.isArray(chat.media) ? chat.media : [];
        if (!mediaList.length) return [];
        const source = chat.source || 'ChatGPT';
        const folderHandle = this.exportHandles[source];
        if (!folderHandle) return [];
        const resolved = [];
        for (const asset of mediaList) {
            try {
                const pathParts = String(asset.path || asset.filename || '').split(/[\\/]/).filter(Boolean);
                if (!pathParts.length) continue;
                let handle = folderHandle;
                for (let i = 0; i < pathParts.length - 1; i += 1) {
                    handle = await handle.getDirectoryHandle(pathParts[i]);
                }
                const fileHandle = await handle.getFileHandle(pathParts[pathParts.length - 1]);
                const file = await fileHandle.getFile();
                resolved.push({ ...asset, url: URL.createObjectURL(file) });
            } catch (error) {
                console.warn('Unable to read media file from export folder:', error);
            }
        }
        return resolved;
    },
    closeChatReader() {
        document.getElementById('chatReaderModal').style.display = 'none';
        const media = document.querySelectorAll('#readerMedia img, #readerMedia video, #readerMedia audio');
        media.forEach(node => {
            if (node.src && node.src.startsWith('blob:')) {
                URL.revokeObjectURL(node.src);
            }
        });
        document.getElementById('readerMedia').innerHTML = '';
    },
    renderChatReader(chat, mediaUrls, linkContext = null) {
        const title = document.getElementById('readerTitle');
        const meta = document.getElementById('readerMeta');
        const summary = document.getElementById('readerSummary');
        const tags = document.getElementById('readerTags');
        const text = document.getElementById('readerText');
        const media = document.getElementById('readerMedia');
        const linkDetails = document.getElementById('readerLinkContext');

        title.textContent = chat.title || 'Conversation';
        meta.textContent = `${chat.source || ''} · ${chat.created_on || 'undated'} · ${chat.closure_reason || ''}${chat.language ? ` · ${chat.language}` : ''}`;
        summary.textContent = chat.summary || '';
        tags.innerHTML = (chat.visible_tags || []).map(name => `<span class="badge">${this.escape(name)}</span>`).join('');
        const shift = document.getElementById('readerShift');
        if (chat.is_mixed && Array.isArray(chat.shift_points) && chat.shift_points.length) {
            shift.hidden = false;
            shift.innerHTML = '<strong>⚠️ MIXED / topic shift detected</strong>' + chat.shift_points.map(p => {
                const label = p.kind === 'tag_change' ? `${this.escape(p.from_tag || '')} → ${this.escape(p.to_tag || '')}` : 'sharp topic drop';
                return `<div class="shift-point">• ${label}${p.preview ? ` · "${this.escape(p.preview)}"` : ''}</div>`;
            }).join('');
        } else {
            shift.hidden = true;
            shift.innerHTML = '';
        }
        if (linkDetails) {
            if (linkContext) {
                const score = Number(linkContext.score);
                const scoreLabel = Number.isFinite(score) ? `${Math.round(score * 100)}%` : 'unscored';
                linkDetails.textContent = `Match score: ${scoreLabel} · ${linkContext.reason || 'No behavioral reasoning available.'}`;
                linkDetails.hidden = false;
            } else {
                linkDetails.textContent = '';
                linkDetails.hidden = true;
            }
        }

        const messageList = Array.isArray(chat.messages) && chat.messages.length ? chat.messages : [{ role: 'user', text: chat.text || '' }];
        text.innerHTML = messageList.map(msg => {
            const role = String(msg.role || 'user').toLowerCase();
            const label = role.includes('assistant') || role.includes('model') ? 'AI' : 'User';
            const body = this.escape(String(msg.text || '')).replace(/\n/g, '<br>');
            return `<div class="message-row ${role.includes('assistant') || role.includes('model') ? 'assistant' : 'user'}">
                <div class="message-label">${label}</div>
                <div class="message-bubble ${role.includes('assistant') || role.includes('model') ? 'assistant' : 'user'}">
                    <div class="message-text">${body}</div>
                </div>
            </div>`;
        }).join('');

        media.innerHTML = (mediaUrls || []).map(asset => {
            if (asset.kind === 'image') {
                return `<div class="media-item"><img src="${asset.url}" alt="${this.escape(asset.filename || 'image')}"><div class="media-caption">${this.escape(asset.filename || 'Image')}</div></div>`;
            }
            if (asset.kind === 'video') {
                return `<div class="media-item"><video controls src="${asset.url}"></video><div class="media-caption">${this.escape(asset.filename || 'Video')}</div></div>`;
            }
            if (asset.kind === 'audio') {
                return `<div class="media-item"><audio controls src="${asset.url}"></audio><div class="media-caption">${this.escape(asset.filename || 'Audio')}</div></div>`;
            }
            return `<div class="media-item"><a href="${asset.url}" target="_blank" rel="noopener noreferrer">${this.escape(asset.filename || 'Attachment')}</a></div>`;
        }).join('');
    },
    async openChat(id, linkContext = null) {
        try {
            const data = await this.fetchJson(`/api/chats/${encodeURIComponent(id)}`);
            const mediaUrls = await this.loadChatMedia(data);
            this.renderChatReader(data, mediaUrls, linkContext);
            document.getElementById('chatReaderModal').style.display = 'flex';
        } catch (error) {
            alert(`Unable to open this conversation: ${error.message || error}`);
        }
    },
    async loadSettings() {
        try {
            const data = await this.fetchJson('/api/settings');
            const settings = data.settings || {};
            this.confidence = Number(settings.confidence ?? 70);
            this.tags = data.tags || [];
            const backend = document.getElementById('layaBackend');
            const model = document.getElementById('layaModel');
            const confidence = document.getElementById('layaConfidence');
            const zipToggle = document.getElementById('zipProcessingToggle');
            if (backend) backend.value = settings.laya_backend || 'auto';
            if (model) model.value = settings.laya_model || 'facebook/bart-large-mnli';
            if (confidence) {
                confidence.value = this.confidence;
                document.getElementById('layaConfidenceVal').innerText = this.confidence;
            }
            if (zipToggle) zipToggle.checked = settings.zip_processing_enabled !== false;
        } catch (error) {
            this.tags = [];
        }
    },
    async resolveOllamaUrl() {
        const urlField = document.getElementById('ollamaUrl');
        try {
            const data = await this.fetchJson('/api/ollama/resolve-url');
            const resolved = data.url || 'http://localhost:11434';
            urlField.value = resolved;
            localStorage.setItem('ollamaUrl', resolved);
            await this.refreshOllamaModels();
        } catch (error) {
            if (!urlField.value) {
                urlField.value = 'http://localhost:11434';
                localStorage.setItem('ollamaUrl', urlField.value);
            }
            await this.refreshOllamaModels();
            await this.loadSettings();
        }
    },
    async refreshOllamaModels() {
        const url = document.getElementById('ollamaUrl')?.value || localStorage.getItem('ollamaUrl') || 'http://localhost:11434';
        const select = document.getElementById('ollamaModel');
        if (!select) return;

        const savedModel = localStorage.getItem('ollamaModel') || 'llama3.1';
        select.innerHTML = '<option value="llama3.1">Loading models…</option>';
        select.disabled = true;

        try {
            const data = await this.fetchJson(`/api/ollama/models?url=${encodeURIComponent(url)}`);
            const models = Array.isArray(data.models) && data.models.length ? data.models : ['llama3.1'];
            select.innerHTML = models.map(model => `<option value="${this.escape(model)}">${this.escape(model)}</option>`).join('');
            const chosen = models.includes(savedModel) ? savedModel : models[0];
            select.value = chosen;
            localStorage.setItem('ollamaModel', chosen);
        } catch (error) {
            select.innerHTML = '<option value="llama3.1">llama3.1</option>';
            localStorage.setItem('ollamaModel', 'llama3.1');
        } finally {
            select.disabled = false;
        }
    },
    switchTab(tab) {
        this.currentTab = tab;
        document.getElementById('reposTab').style.display = tab === 'repos' ? 'block' : 'none';
        document.getElementById('layaTab').style.display = tab === 'laya' ? 'block' : 'none';
        document.getElementById('chatsTab').style.display = tab === 'chats' ? 'block' : 'none';
        document.querySelectorAll('.nav-btn:not(.outline)').forEach(b => b.classList.remove('active'));
        const button = Array.from(document.querySelectorAll('.nav-btn')).find(node => node.textContent.includes(tab === 'repos' ? 'GitHub Repos' : tab === 'laya' ? 'Laya Scan' : tab === 'chats' ? 'Chat AI Corpus' : ''));
        if (button) button.classList.add('active');
        if (tab === 'chats') this.pollChats();
        if (tab === 'laya') this.pollData();
        if (tab === 'repos') this.pollData();
    },
    async toggleSettings() {
        const m = document.getElementById('settingsModal');
        const isHidden = m.style.display === 'none' || !m.style.display;
        m.style.display = isHidden ? 'flex' : 'none';
        if (isHidden) {
            await this.refreshOllamaModels();
        }
    },
    async saveSettings() {
        const url = document.getElementById('ollamaUrl').value.trim() || 'http://localhost:11434';
        const model = document.getElementById('ollamaModel')?.value || localStorage.getItem('ollamaModel') || 'llama3.1';
        localStorage.setItem('ghToken', document.getElementById('ghToken').value);
        localStorage.setItem('ollamaUrl', url);
        localStorage.setItem('ollamaModel', model);
        localStorage.setItem('cacheSize', document.getElementById('cacheSlider').value);
        const payload = {
            cache_size: document.getElementById('cacheSlider').value,
            ollama_url: url,
            ollama_model: model,
            zip_processing_enabled: document.getElementById('zipProcessingToggle')?.checked !== false,
        };
        await this.fetchJson('/api/settings', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(payload) });
        this.toggleSettings();
    },
    async openLayaSettings() {
        await this.loadSettings();
        document.getElementById('layaModal').style.display = 'flex';
    },
    async saveLayaSettings() {
        const body = {
            laya_backend: document.getElementById('layaBackend').value,
            laya_model: document.getElementById('layaModel').value,
            confidence: Number(document.getElementById('layaConfidence').value),
        };
        await this.fetchJson('/api/settings', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(body) });
        this.confidence = body.confidence;
        document.getElementById('layaModal').style.display = 'none';
        this.pollData();
    },
    async openTagEditor() {
        await this.refreshTagEditor();
        document.getElementById('tagModal').style.display = 'flex';
    },
    async refreshTagEditor() {
        const data = await this.fetchJson('/api/tags');
        this.tags = data.tags || [];
        const list = document.getElementById('tagEditorList');
        list.innerHTML = this.tags.map(tag => `
            <div class="tag-editor-row" data-tag-id="${tag.id}">
                <input type="color" value="${tag.color || '#60a5fa'}" data-role="color">
                <input type="text" value="${this.escape(tag.name)}" data-role="name">
                <button class="btn outline" data-action="save">Save</button>
                <button class="btn outline" data-action="delete">Delete</button>
            </div>
        `).join('');
        list.querySelectorAll('.tag-editor-row').forEach(row => {
            const id = row.dataset.tagId;
            row.querySelector('[data-action="save"]').onclick = () => this.updateTag(id, row);
            row.querySelector('[data-action="delete"]').onclick = () => this.deleteTag(id);
        });
    },
    async createTag() {
        const name = document.getElementById('newTagName').value.trim();
        const color = document.getElementById('newTagColor').value;
        if (!name) return;
        try {
            await this.fetchJson('/api/tags', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({name, color}) });
            document.getElementById('newTagName').value = '';
            await this.refreshTagEditor();
        } catch (error) {
            alert(error.message || 'Unable to create the tag.');
        }
    },
    async updateTag(id, row) {
        const name = row.querySelector('[data-role="name"]').value.trim();
        const color = row.querySelector('[data-role="color"]').value;
        try {
            await this.fetchJson(`/api/tags/${encodeURIComponent(id)}`, { method: 'PUT', headers: {'Content-Type':'application/json'}, body: JSON.stringify({name, color}) });
            await this.refreshTagEditor();
        } catch (error) {
            alert(error.message || 'Unable to update the tag.');
        }
    },
    async deleteTag(id) {
        if (!id || !confirm('Delete this tag from the shared taxonomy?')) return;
        try {
            await this.fetchJson(`/api/tags/${encodeURIComponent(id)}`, { method: 'DELETE' });
            await this.refreshTagEditor();
            await this.pollChats();
        } catch (error) {
            alert(error.message || 'Unable to delete the tag.');
        }
    },
    readSyncScopes() {
        try {
            const saved = JSON.parse(localStorage.getItem('syncScopes') || 'null');
            if (Array.isArray(saved)) {
                const valid = saved.filter(scope => this.SYNC_SCOPES.includes(scope));
                if (valid.length) return valid;
            }
        } catch (error) {
            console.warn('Unable to read saved sync scopes:', error);
        }
        return [...this.SYNC_SCOPES];
    },
    saveSyncScopes(scopes) {
        localStorage.setItem('syncScopes', JSON.stringify(scopes));
    },
    async openSyncScopeModal() {
        if (this.isSaas === undefined) {
            await this.bootstrap();
        }
        if (this.isSaas) {
            if (!this.authenticated || !this.githubLogin) {
                return alert("Please sign in with GitHub to sync your repositories.");
            }
        } else if (!localStorage.getItem('ghToken')) {
            return alert("Please configure GitHub PAT in settings.");
        }
        const saved = this.readSyncScopes();
        document.querySelectorAll('.sync-scope').forEach(box => {
            box.checked = saved.includes(box.value);
        });
        this.updateSyncScopeAll();
        const force = document.getElementById('syncForceReanalyze');
        if (force) force.checked = localStorage.getItem('syncForceReanalyze') === '1';
        document.getElementById('syncScopeModal').style.display = 'flex';
    },
    closeSyncScopeModal() {
        document.getElementById('syncScopeModal').style.display = 'none';
    },
    toggleAllSyncScopes(checked) {
        document.querySelectorAll('.sync-scope').forEach(box => {
            box.checked = !!checked;
        });
        this.updateSyncScopeAll();
    },
    updateSyncScopeAll() {
        const boxes = [...document.querySelectorAll('.sync-scope')];
        const all = document.getElementById('syncScopeAll');
        if (!all) return;
        const checked = boxes.filter(box => box.checked).length;
        all.checked = boxes.length > 0 && checked === boxes.length;
        all.indeterminate = checked > 0 && checked < boxes.length;
    },
    selectedSyncScopes() {
        return [...document.querySelectorAll('.sync-scope')]
            .filter(box => box.checked)
            .map(box => box.value);
    },
    async startScopedSync() {
        const scopes = this.selectedSyncScopes();
        if (!scopes.length) {
            return alert('Select at least one repository scope.');
        }
        const forceBox = document.getElementById('syncForceReanalyze');
        const forceReanalyze = !!(forceBox && forceBox.checked);
        this.saveSyncScopes(scopes);
        localStorage.setItem('syncForceReanalyze', forceReanalyze ? '1' : '0');
        this.closeSyncScopeModal();
        await this.scanRepos(scopes, forceReanalyze);
    },
    async scanRepos(scopes = null, forceReanalyze = false) {
        if (this.isSaas === undefined) {
            await this.bootstrap();
        }
        const selectedScopes = Array.isArray(scopes) && scopes.length ? scopes : this.readSyncScopes();
        if (!selectedScopes.length) {
            return alert('Select at least one repository scope.');
        }
        let token = null;
        if (this.isSaas) {
            // SaaS sync uses the GitHub OAuth token stored server-side; a local
            // PAT is never required (and the PAT input is hidden in this mode).
            if (!this.authenticated || !this.githubLogin) {
                return alert("Please sign in with GitHub to sync your repositories.");
            }
        } else {
            token = localStorage.getItem('ghToken');
            if (!token) return alert("Please configure GitHub PAT in settings.");
        }
        const url = localStorage.getItem('ollamaUrl') || 'http://localhost:11434';
        const model = localStorage.getItem('ollamaModel') || 'llama3.1';
        document.getElementById('repoStatus').innerText = "Listing repositories...";
        try {
            const payload = { ollama_url: url, ollama_model: model, scopes: selectedScopes, force_reanalyze: !!forceReanalyze };
            if (token) payload.token = token;
            const data = await this.fetchJson('/api/github/scan', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(payload) });
            if (data.repos) {
                this.renderRepoProgress(data);
                this.renderRepos(data.repos, 'repoContainer');
                this.renderRepos(data.repos.filter(repo => repo.status === 'ready' || Object.keys(repo.tags || {}).length), 'layaContainer');
            }
            document.getElementById('repoStatus').innerText = data.error || '';
        } catch (error) {
            document.getElementById('repoStatus').innerText = `⚠️ ${error.message || 'Unable to sync repositories.'}`;
        }
    },
    async resyncRepo(id) {
        return this.triggerRepoAction(id, 'resync');
    },
    async reanalyzeRepo(id) {
        return this.triggerRepoAction(id, 'reanalyze');
    },
    async triggerRepoAction(id, action) {
        const card = document.querySelector(`[data-repo-id="${String(id)}"]`);
        const button = card ? card.querySelector(action === 'resync' ? '.resync-btn' : '.reanalyze-btn') : null;
        const label = action === 'resync' ? 'Resyncing repository…' : 'Re-evaluating repository…';
        const status = document.getElementById('repoStatus');
        if (status) status.innerText = label;
        if (button) button.disabled = true;
        try {
            const body = {
                ollama_url: localStorage.getItem('ollamaUrl') || 'http://localhost:11434',
                ollama_model: localStorage.getItem('ollamaModel') || 'llama3.1',
            };
            if (!this.isSaas) body.token = localStorage.getItem('ghToken') || '';
            const data = await this.fetchJson(`/api/repos/${encodeURIComponent(id)}/${action}`, {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify(body),
            });
            if (status) {
                status.innerText = data.changed === false
                    ? 'Repository unchanged — refreshing Markdown vectors.'
                    : `${action === 'resync' ? 'Resync' : 'Re-evaluation'} queued.`;
            }
            await this.pollData();
        } catch (error) {
            if (status) status.innerText = `⚠️ ${error.message || 'Unable to queue the repository job.'}`;
        } finally {
            if (button) button.disabled = false;
        }
    },
    async uploadChats(sourceType = null) {
        const inputId = sourceType === 'ChatGPT' ? 'chatUploadChatGPT' : sourceType === 'Gemini' ? 'chatUploadGemini' : 'chatInput';
        const input = document.getElementById(inputId);
        if (!input || !input.files.length) return;
        const files = Array.from(input.files);
        const LARGE = 20 * 1024 * 1024;
        try {
            if (files.some(file => file.size >= LARGE)) {
                // Cloudflare-safe chunked upload for large exports.
                await this.uploadChatsChunked(sourceType, files);
                input.value = '';
                return;
            }
            const formData = new FormData();
            for (const file of files) {
                formData.append('file', file);
            }
            if (sourceType) {
                formData.append('source_type', sourceType);
            }
            formData.append('ollama_url', localStorage.getItem('ollamaUrl') || 'http://localhost:11434');
            formData.append('ollama_model', localStorage.getItem('ollamaModel') || 'llama3.1');
            document.getElementById('chatStatus').innerText = "⏳ Parsing...";
            const data = await this.fetchJson('/api/upload_chats', { method: 'POST', body: formData });
            document.getElementById('chatStatus').innerText = `✅ Processed ${data.count} chats.`;
            input.value = '';
            await this.listChatFiles();
            await this.pollChats();
        } catch (error) {
            document.getElementById('chatStatus').innerText = `⚠️ ${error.message || 'Unable to process the chat export.'}`;
        }
    },
    async listChatFiles() {
        const data = await this.fetchJson('/api/chat_files');
        const list = document.getElementById('chatFilesList');
        if (!data.files || !data.files.length) {
            list.innerHTML = '<div class="muted">No uploaded chat files yet.</div>';
            return;
        }
        list.innerHTML = data.files.map(file => `
            <div class="file-item">
                <span>${this.escape(file.name)}</span>
                <small>${this.escape(file.uploaded_at)}</small>
                <button class="btn outline" data-file="${this.escape(file.name)}">Delete</button>
            </div>
        `).join('');
        list.querySelectorAll('[data-file]').forEach(button => {
            button.addEventListener('click', () => this.deleteChatFile(button.dataset.file));
        });
    },
    async submitAssign(action) {
        const tag_ids = [...document.querySelectorAll('#assignTagList input:checked')].map(input => input.value);
        const body = {action, tag_ids, repo_ids: [], chat_ids: []};
        if (this.assignTarget === 'repos') body.repo_ids = [...this.selectedRepos];
        else body.chat_ids = [...this.selectedChats];
        try {
            await this.fetchJson('/api/tags/assign', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(body) });
        } catch (error) {
            alert(error.message || 'Unable to update tag assignments.');
            return;
        }
        document.getElementById('assignModal').style.display = 'none';
        if (this.assignTarget === 'repos') {
            this.selectedRepos.clear();
            this.updateBulk('repos');
        } else {
            this.selectedChats.clear();
            this.updateBulk('chats');
        }
        this.pollData();
        this.pollChats();
    },
    async deleteChatFile(name) {
        if (!name || !confirm(`Remove ${name} and its conversations from this session?`)) return;
        try {
            const data = await this.fetchJson(`/api/chat_files/${encodeURIComponent(name)}`, { method: 'DELETE' });
            document.getElementById('chatStatus').innerText = `🗑️ Removed ${data.removed}.`;
            this.selectedChats.clear();
            this.updateBulk('chats');
            await this.listChatFiles();
            await this.pollChats();
            await this.pollData();
        } catch (error) {
            document.getElementById('chatStatus').innerText = `⚠️ ${error.message || 'Unable to remove the chat file.'}`;
        }
    },
    async pollData() {
        try {
            const stats = await this.fetchJson('/api/stats');
            document.getElementById('statLoc').innerText = stats.total_loc;
            document.getElementById('statDead').innerText = stats.abandoned_count;
            const rData = await this.fetchJson('/api/repos');
            this.renderRepoProgress(rData);
            this.renderLinkProgress(rData);
            this.renderRepos(rData.repos || [], 'repoContainer');
            this.renderRepos((rData.repos || []).filter(repo => repo.status === 'ready' || Object.keys(repo.tags || {}).length), 'layaContainer');
            this.setLoading(false);
            this.saveSnapshot(stats, rData.repos || []);
            if (document.getElementById('chatsTab').style.display !== 'none') {
                await this.pollChats();
            }
        } catch (error) {
            this.setLoading(false);
            console.warn('Unable to refresh repo state:', error.message || error);
        }
    },
    renderRepoProgress(data) {
        const total = data.total_count || 0;
        const analyzed = data.analyzed_count || 0;
        const block = document.getElementById('repoProgress');
        if (!total) {
            block.hidden = true;
            return;
        }
        block.hidden = false;
        const pct = Math.round((analyzed / total) * 100);
        document.getElementById('repoProgressBar').style.width = pct + '%';
        document.getElementById('repoProgressLabel').textContent = `${pct}% · ${analyzed}/${total} ready · ${data.cached_count || 0} cached`;
        const lines = (data.scan_log || []).map(entry => entry.message).join('\n');
        document.getElementById('scanLog').textContent = lines;
    },
    renderLinkProgress(data) {
        const block = document.getElementById('linkProgress');
        const total = data.link_total || 0;
        if (!data.link_in_progress || !total) {
            block.hidden = true;
            return;
        }
        block.hidden = false;
        const done = data.link_done || 0;
        const pct = Math.round((done / total) * 100);
        document.getElementById('linkProgressBar').style.width = pct + '%';
        document.getElementById('linkProgressLabel').textContent = `${pct}% · ${done}/${total} repos`;
    },
    async linkConversations() {
        const status = document.getElementById('repoStatus');
        status.innerText = 'Linking conversations...';
        try {
            const data = await this.fetchJson('/api/link_chats', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({
                    ollama_url: localStorage.getItem('ollamaUrl') || 'http://localhost:11434',
                    ollama_model: localStorage.getItem('ollamaModel') || 'llama3.1',
                }),
            });
            if (data.error) {
                status.innerText = data.error;
                return;
            }
            status.innerText = 'Linking conversations...';
            this.renderLinkProgress(data);
            this.renderRepos(data.repos || []);
        } catch (error) {
            status.innerText = `⚠️ ${error.message || 'Unable to start the conversation link pass.'}`;
        }
    },
    normalizeRepo(repo) {
        const raw = repo || {};
        const fullName = String(raw.full_name || raw.name || '').trim();
        const name = String(raw.name || fullName || 'Repository').trim() || 'Repository';
        let status = String(raw.status || 'pending').trim().toLowerCase();
        if (!['pending', 'analyzing', 'ready', 'error'].includes(status)) status = 'pending';
        const description = String(raw.description || '').trim() || fullName || 'GitHub repository';
        return {
            ...raw,
            name,
            full_name: fullName || name,
            status,
            description,
            tshirt: raw.tshirt || '…',
            mood: raw.mood || '…',
            linked_chats: Array.isArray(raw.linked_chats) ? raw.linked_chats : [],
        };
    },
    renderRepos(repos, containerId = 'repoContainer') {
        const c = document.getElementById(containerId);
        if (!c) return;
        if (containerId === 'repoContainer') this.repoMap = {};
        const seen = new Set();
        (Array.isArray(repos) ? repos : []).forEach(rawRepo => {
            if (!rawRepo || rawRepo.id === undefined || rawRepo.id === null) return;
            const id = String(rawRepo.id);
            const previous = containerId === 'repoContainer' ? (this.repoMap[id] || {}) : {};
            // Keep the last non-empty value for every field, so a partial poll
            // response can never blank an already rendered card.
            const merged = { ...previous };
            Object.entries(rawRepo).forEach(([key, value]) => {
                if (value !== undefined && value !== null && value !== '') merged[key] = value;
            });
            const repo = this.normalizeRepo(merged);
            if (containerId === 'repoContainer') this.repoMap[id] = repo;
            seen.add(id);
            try {
                let card = c.querySelector(`[data-repo-id="${id}"]`);
                if (!card) {
                    card = document.createElement('div');
                    card.className = 'card repo-card';
                    card.dataset.repoId = id;
                    card.innerHTML = `
                        <label class="card-check"><input type="checkbox"></label>
                        <h3 data-field="title"></h3>
                        <div class="chip-row" data-field="status"></div>
                        <div class="chip-row" data-field="badges"></div>
                        <div class="chip-row" data-field="tags"></div>
                        <div class="card-desc"><span data-field="description"></span></div>
                        <div class="card-footer">
                            <button type="button" class="btn outline full links-btn"></button>
                            <button type="button" class="btn outline full travel-btn" style="border-color:var(--primary); color:var(--primary);">⏳ Gen Time Travel Prompt</button>
                            <div class="card-icon-actions">
                                <button type="button" class="icon-action resync-btn" title="Resync repository (fetch latest metadata and ZIP)">↻ <span>Resync</span></button>
                                <button type="button" class="icon-action reanalyze-btn" title="Re-evaluate with the current LLM model">✦ <span>Re-evaluate</span></button>
                            </div>
                        </div>
                    `;
                    card.querySelector('input').addEventListener('change', (event) => {
                        if (event.target.checked) this.selectedRepos.add(id);
                        else this.selectedRepos.delete(id);
                        this.updateBulk('repos');
                    });
                    card.querySelector('.links-btn').addEventListener('click', () => this.openLinks(id));
                    card.querySelector('.travel-btn').addEventListener('click', (event) => this.generateTimeTravel(id, event));
                    card.querySelector('.resync-btn').addEventListener('click', () => this.resyncRepo(id));
                    card.querySelector('.reanalyze-btn').addEventListener('click', () => this.reanalyzeRepo(id));
                    c.appendChild(card);
                }
                const title = String(repo.name || '').split('/').pop() || repo.full_name || 'Repository';
                card.querySelector('[data-field="title"]').textContent = title;
                const status = repo.status;
                card.querySelector('[data-field="status"]').innerHTML = `<span class="badge status-${this.escape(status)}">${this.escape(status.toUpperCase())}${repo.cache_hit && status === 'ready' ? ' · cache' : ''}</span>`;
                const modelBadge = repo.analyzed_model
                    ? `<span class="badge model" title="Analysis model">${this.escape(repo.analyzed_model)}</span>`
                    : '';
                const commitBadge = repo.commit_sha
                    ? `<span class="badge commit" title="Analyzed commit">${this.escape(String(repo.commit_sha).slice(0, 7))}</span>`
                    : '';
                card.querySelector('[data-field="badges"]').innerHTML = `
                    <span class="badge tshirt">Effort: ${this.escape(repo.tshirt)}</span>
                    <span class="badge mood">Mood: ${this.escape(repo.mood)}</span>
                    ${modelBadge}${commitBadge}
                `;
                card.querySelector('[data-field="tags"]').innerHTML = this.visibleTags(repo).map(name => `<span class="badge">${this.escape(name)}</span>`).join('');
                card.querySelector('[data-field="description"]').textContent = repo.description;
                const links = repo.linked_chats;
                const linkButton = card.querySelector('.links-btn');
                linkButton.textContent = links.length === 1 ? '1 conversation' : `${links.length} conversations`;
                const button = card.querySelector('.travel-btn');
                button.disabled = status !== 'ready';
                card.querySelector('input').checked = this.selectedRepos.has(id);
            } catch (error) {
                console.warn(`Unable to render repo card ${id}:`, error);
            }
        });
        c.querySelectorAll('[data-repo-id]').forEach(card => {
            if (!seen.has(card.dataset.repoId)) card.remove();
        });
        if (this.linkRepoId && document.getElementById('linkModal').style.display === 'flex') {
            this.renderLinkList(this.linkRepoId);
        }
    },
    openLinks(repoId) {
        this.linkRepoId = String(repoId);
        this.linkRenderSignature = null;
        this.renderLinkList(this.linkRepoId);
        document.getElementById('linkModal').style.display = 'flex';
    },
    renderLinkList(repoId) {
        const repo = this.repoMap[String(repoId)];
        const title = document.getElementById('linkModalTitle');
        const list = document.getElementById('linkList');
        const name = repo ? ((repo.name || '').split('/').pop() || repo.name || 'Repository') : '';
        title.textContent = repo ? `Linked conversations · ${name}` : 'Linked conversations';
        const links = repo && Array.isArray(repo.linked_chats) ? repo.linked_chats : [];
        const signature = `${repoId}|${JSON.stringify(links)}`;
        if (this.linkRenderSignature === signature) return;
        this.linkRenderSignature = signature;
        if (!links.length) {
            list.innerHTML = '<div class="muted">No conversations linked.</div>';
            return;
        }
        list.innerHTML = links.map(link => `
            <div class="link-row" data-fingerprint="${this.escape(link.fingerprint || '')}">
                <div>
                    <strong>${this.escape(link.title || 'Conversation')}</strong>
                    <div class="muted">${this.escape(link.reason || '')}</div>
                    <div class="muted">Score ${this.escape(String(link.score ?? ''))}${link.pinned ? ' · pinned' : ''}</div>
                </div>
                <div class="link-actions">
                    <button type="button" class="btn outline" data-action="open" ${link.available ? '' : 'disabled'}>Open</button>
                    <button type="button" class="btn outline" data-action="pin">${link.pinned ? 'Unpin' : 'Pin'}</button>
                    <button type="button" class="btn outline" data-action="unlink">Unlink</button>
                </div>
            </div>
        `).join('');
        if (!this.linkListBound) {
            this.linkListBound = true;
            list.addEventListener('click', event => {
                const button = event.target.closest('[data-action]');
                if (!button) return;
                const row = button.closest('.link-row');
                if (!row) return;
                const fingerprint = row.dataset.fingerprint;
                const currentRepo = this.repoMap[String(this.linkRepoId)];
                const link = (currentRepo && (currentRepo.linked_chats || [])).find(item => item.fingerprint === fingerprint);
                const action = button.dataset.action;
                if (action === 'open') {
                    if (link && link.chat_id) this.openChat(link.chat_id, link);
                } else if (action === 'pin') {
                    this.updateLink(fingerprint, link && link.pinned ? 'unpin' : 'pin');
                } else if (action === 'unlink') {
                    this.updateLink(fingerprint, 'unlink');
                }
            });
        }
    },
    async updateLink(fingerprint, action) {
        if (!this.linkRepoId || !fingerprint) return;
        try {
            await this.fetchJson(`/api/repos/${encodeURIComponent(this.linkRepoId)}/links/${encodeURIComponent(fingerprint)}`, {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({action}),
            });
            await this.pollData();
        } catch (error) {
            alert(error.message || 'Unable to update this conversation link.');
        }
    },
    visibleTags(entity) {
        const threshold = (Number(this.confidence) || 0) / 100;
        const names = new Set();
        (entity.manual_tags || []).forEach(id => {
            const tag = this.tags.find(item => item.id === id || item.name === id);
            names.add(tag ? tag.name : id);
        });
        Object.entries(entity.tags || {}).forEach(([name, score]) => {
            if (Number(score) < threshold) return;
            const known = this.tags.length ? this.tags.some(tag => tag.name === name || tag.id === name) : true;
            if (known) names.add(name);
        });
        (entity.visible_tags || entity.tag_names || []).forEach(name => names.add(name));
        return [...names];
    },
    updateBulk(kind) {
        const selected = kind === 'repos' ? this.selectedRepos : this.selectedChats;
        const bar = document.getElementById(kind === 'repos' ? 'repoBulk' : 'chatBulk');
        const label = document.getElementById(kind === 'repos' ? 'repoBulkCount' : 'chatBulkCount');
        bar.hidden = selected.size === 0;
        label.textContent = `${selected.size} selected`;
    },
    clearSelection(kind) {
        const selected = kind === 'repos' ? this.selectedRepos : this.selectedChats;
        selected.clear();
        this.updateBulk(kind);
        if (kind === 'repos') this.pollData();
        else this.pollChats();
    },
    async openAssign(kind) {
        this.assignTarget = kind;
        try {
            await this.refreshTagEditor();
            const list = document.getElementById('assignTagList');
            list.innerHTML = this.tags.map(tag => `
                <label class="tag-editor-row"><input type="checkbox" value="${tag.id}"> <span>${this.escape(tag.name)}</span></label>
            `).join('');
            document.getElementById('assignModal').style.display = 'flex';
        } catch (error) {
            alert(error.message || 'Unable to load the tag list.');
        }
    },
    async pollChats() {
        try {
            const data = await this.fetchJson('/api/chats/overview');
            this.renderChatProgress(data);
            this.renderChatSummary(data);
            this.renderHeatmap(data.heatmap || []);
            this.renderTagStats(data.tag_counts || []);
            this.renderChatList(data.chats || []);
        } catch (error) {
            console.warn('Unable to refresh chat corpus:', error.message || error);
        }
    },
    renderChatProgress(data) {
        const block = document.getElementById('chatProgress');
        if (!data.retag_in_progress || !data.retag_total) {
            block.hidden = true;
            return;
        }
        block.hidden = false;
        const pct = Math.round((data.retag_done / data.retag_total) * 100);
        document.getElementById('chatProgressBar').style.width = pct + '%';
        document.getElementById('chatProgressLabel').textContent = `${pct}% · ${data.retag_done}/${data.retag_total} tagged`;
    },
    renderChatSummary(data) {
        const sources = Object.entries(data.sources || {}).map(([name, count]) => `${count} ${name}`).join(' · ') || 'no source';
        const closures = Object.entries(data.closures || {}).map(([name, count]) => `${count} ${name}`).join(' · ');
        const count = data.total || 0;
        const noun = count === 1 ? 'conversation' : 'conversations';
        document.getElementById('chatSummary').textContent = `${count} ${noun} · ${sources} · dated ${data.dated || 0} · undated ${data.undated || 0}${closures ? ' · ' + closures : ''}`;
    },
    renderHeatmap(days) {
        const host = document.getElementById('chatHeatmap');
        if (!days.length) {
            host.innerHTML = '';
            return;
        }
        const max = Math.max(1, ...days.map(day => day.count));
        const firstDate = new Date(`${days[0].date}T00:00:00Z`);
        const leading = Number.isNaN(firstDate.getTime()) ? 0 : firstDate.getUTCDay();
        const blanks = Array.from({ length: leading }, () => '<span class="heat-cell empty" aria-hidden="true"></span>').join('');
        host.innerHTML = blanks + days.map(day => {
            const level = day.count === 0 ? 0 : Math.min(4, Math.ceil((day.count / max) * 4));
            return `<span class="heat-cell level-${level}" title="${this.escape(day.date)}: ${day.count}" aria-label="${this.escape(day.date)}: ${day.count} conversations"></span>`;
        }).join('');
    },
    renderTagStats(counts) {
        const host = document.getElementById('chatTagStats');
        host.innerHTML = counts.map(tag => `<div class="tag-stat"><strong>${tag.count}</strong> <span>${this.escape(tag.name)}</span></div>`).join('');
    },
    renderChatList(chats) {
        const c = document.getElementById('chatContainer');
        const seen = new Set();
        chats.forEach(chat => {
            const id = String(chat.id);
            seen.add(id);
            let card = c.querySelector(`[data-chat-id="${id}"]`);
            if (!card) {
                card = document.createElement('div');
                card.className = 'card';
                card.dataset.chatId = id;
                card.innerHTML = `
                    <label class="card-check"><input type="checkbox"></label>
                    <h3 data-field="title"></h3>
                    <div class="chip-row" data-field="meta"></div>
                    <div class="chip-row" data-field="tags"></div>
                    <div class="card-desc" data-field="summary"></div>
                    <button class="btn outline full read-btn">Read</button>
                `;
                card.querySelector('input').addEventListener('change', (event) => {
                    if (event.target.checked) this.selectedChats.add(id);
                    else this.selectedChats.delete(id);
                    this.updateBulk('chats');
                });
                card.querySelector('.read-btn').addEventListener('click', () => this.openChat(id));
                c.appendChild(card);
            }
            card.querySelector('[data-field="title"]').textContent = chat.title || 'Imported Chat';
            card.querySelector('[data-field="meta"]').innerHTML = `
                <span class="badge">${this.escape(chat.source || '')}</span>
                <span class="badge">${this.escape(chat.created_on || 'undated')}</span>
                <span class="badge">${this.escape(chat.closure_reason || '')}</span>
            `;
            card.querySelector('[data-field="tags"]').innerHTML = (chat.tags || []).map(name => `<span class="badge">${this.escape(name)}</span>`).join('');
            card.querySelector('[data-field="summary"]').textContent = chat.summary || '';
            card.querySelector('input').checked = this.selectedChats.has(id);
        });
        c.querySelectorAll('[data-chat-id]').forEach(card => {
            if (!seen.has(card.dataset.chatId)) card.remove();
        });
    },
    async retagChats() {
        const status = document.getElementById('chatStatus');
        status.innerText = 'Recalculating tags...';
        try {
            await this.fetchJson('/api/chats/retag', { method: 'POST' });
            await this.pollChats();
        } catch (error) {
            status.innerText = `⚠️ ${error.message || 'Unable to retag conversations.'}`;
        }
    },
    async generateTimeTravel(repoId, event) {
        const btn = event.currentTarget; const originalText = btn.innerText; btn.innerText = "⏳ Generating...";
        try {
            const data = await this.fetchJson(`/api/time_travel/${repoId}`, { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({token: localStorage.getItem('ghToken')}) });
            document.getElementById('ttPromptArea').value = data.prompt;
            document.getElementById('ttModal').style.display = 'flex';
        } catch (error) {
            alert(`Unable to build the Time Travel prompt: ${error.message || error}`);
        } finally {
            btn.innerText = originalText;
        }
    },
    copyPrompt() {
        const text = document.getElementById('ttPromptArea'); text.select(); document.execCommand('copy');
        alert("Copied!");
    },
    async openGraveyardAnalytics() {
        const data = await this.fetchJson('/api/analytics');
        
        document.getElementById('axFresh').innerText = data.coma_index.Fresh;
        document.getElementById('axDecomp').innerText = data.coma_index.Decomposing;
        document.getElementById('axSkeleton').innerText = data.coma_index.Skeleton;
        document.getElementById('axFossil').innerText = data.coma_index.Fossil;
        
        document.getElementById('axFrustrated').innerText = data.mood_xray.Frustrated;
        document.getElementById('axBored').innerText = data.mood_xray.Bored;
        document.getElementById('axDone').innerText = data.mood_xray.Done;
        
        document.getElementById('axAiScore').innerText = data.ai_match_score + '%';
        
        const maxTs = Math.max(1, data.tshirt_cost.S, data.tshirt_cost.M, data.tshirt_cost.L, data.tshirt_cost.XL);
        const TRACK_HEIGHT = 80;
        const barHeight = value => {
            const count = Number(value) || 0;
            if (!count) return '0px';
            return `${Math.max(6, Math.round((count / maxTs) * TRACK_HEIGHT))}px`;
        };
        document.getElementById('axS').style.height = barHeight(data.tshirt_cost.S);
        document.getElementById('axM').style.height = barHeight(data.tshirt_cost.M);
        document.getElementById('axL').style.height = barHeight(data.tshirt_cost.L);
        document.getElementById('axXL').style.height = barHeight(data.tshirt_cost.XL);
        
        document.getElementById('analyticsModal').style.display = 'flex';
    },
    takeScreenshot() {
        const modal = document.getElementById('analyticsDashboard');
        const btns = modal.querySelector('.no-print');
        btns.style.display = 'none';
        
        html2canvas(modal, { backgroundColor: '#0a0a0a', scale: 2 }).then(canvas => {
            const link = document.createElement('a');
            link.download = 'graveyard_analytics.png';
            link.href = canvas.toDataURL('image/png');
            link.click();
            btns.style.display = 'flex';
        });
    },
    loginWithGithub() {
        window.location.href = '/auth/github';
    },
    openAdminLogin() {
        document.getElementById('adminLoginModal').style.display = 'flex';
    },
    async adminLogin() {
        const token = document.getElementById('adminTokenInput').value.trim();
        if (!token) return;
        try {
            const data = await this.fetchJson('/api/admin/login', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ token }),
            });
            if (data.status === 'success') window.location.reload();
        } catch (error) {
            alert(`Admin login failed: ${error.message || error}`);
        }
    },
    signOut() {
        this.clearSnapshot();
        const path = this.isAdmin ? '/api/admin/logout' : '/auth/logout';
        if (this.isAdmin) {
            this.fetchJson(path, { method: 'POST' }).then(() => window.location.reload());
        } else {
            window.location.href = path;
        }
    },
    async openAdminSettings() {
        try {
            const data = await this.fetchJson('/api/admin/settings');
            const s = data.settings || {};
            document.getElementById('primaryLlmProvider').value = s.primary_llm_provider || 'ollama';
            document.getElementById('adminOllamaUrl').value = s.ollama_url || '';
            document.getElementById('adminOllamaModel').value = s.ollama_model || '';
            document.getElementById('adminDeepseekKey').value = '';
            document.getElementById('adminDeepseekKey').placeholder = s.deepseek_api_key === 'configured' ? 'configured (leave blank to keep)' : '';
            document.getElementById('adminDeepseekModel').value = s.deepseek_model || 'deepseek-chat';
            document.getElementById('adminPrimaryEmbedUrl').value = s.primary_embedding_url || '';
            document.getElementById('adminFallbackEmbedUrl').value = s.embedding_fallback_url || '';
            document.getElementById('adminEmbedModel').value = s.embedding_model || 'bge-m3';
            document.getElementById('adminSettingsModal').style.display = 'flex';
        } catch (error) {
            alert(`Unable to load infrastructure settings: ${error.message || error}`);
        }
    },
    async saveAdminSettings() {
        const deepseekKey = document.getElementById('adminDeepseekKey').value.trim();
        const payload = {
            primary_llm_provider: document.getElementById('primaryLlmProvider').value,
            ollama_url: document.getElementById('adminOllamaUrl').value.trim(),
            ollama_model: document.getElementById('adminOllamaModel').value.trim(),
            deepseek_model: document.getElementById('adminDeepseekModel').value.trim(),
            primary_embedding_url: document.getElementById('adminPrimaryEmbedUrl').value.trim(),
            embedding_fallback_url: document.getElementById('adminFallbackEmbedUrl').value.trim(),
            embedding_model: document.getElementById('adminEmbedModel').value.trim(),
        };
        if (deepseekKey) payload.deepseek_api_key = deepseekKey;
        try {
            await this.fetchJson('/api/admin/settings', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            document.getElementById('adminSettingsModal').style.display = 'none';
        } catch (error) {
            alert(`Unable to save infrastructure settings: ${error.message || error}`);
        }
    },
    async searchCorpus() {
        const q = document.getElementById('corpusSearch').value.trim();
        const mode = document.getElementById('corpusSearchMode').value;
        const host = document.getElementById('searchResults');
        if (!q) { host.innerHTML = ''; return; }
        host.innerHTML = '<div class="muted">Searching…</div>';
        try {
            const data = await this.fetchJson(`/api/search?q=${encodeURIComponent(q)}&mode=${encodeURIComponent(mode)}`);
            const results = (data.results || {});
            const chats = results.chats || [];
            const repos = results.repos || [];
            const repoDocs = results.repo_docs || [];
            if (!chats.length && !repos.length && !repoDocs.length) {
                host.innerHTML = '<div class="muted">No matches.</div>';
                return;
            }
            const dateLabel = value => value ? String(value).slice(0, 10) : '';
            host.innerHTML = [
                ...repos.map(r => `
                    <div class="search-result" data-repo="${this.escape(r.id)}">
                        <div><strong>📦 ${this.escape(r.full_name || '')}</strong>
                        <div class="muted">${this.escape(r.description || '')}</div></div>
                        <span class="match">repo</span>
                    </div>`),
                ...repoDocs.map(d => `
                    <div class="search-result" data-repo="${this.escape(d.repo_id)}">
                        <div><strong>📄 ${this.escape(d.full_name || '')} · ${this.escape(d.file_path || '')}</strong>
                        <div class="muted">${this.escape((d.text || '').slice(0, 220))}</div>
                        <div class="muted">${this.escape(dateLabel(d.pushed_at))}${d.commit_sha ? ' · ' + this.escape(String(d.commit_sha).slice(0, 7)) : ''}</div></div>
                        <span class="match">📄 Repo Doc</span>
                    </div>`),
                ...chats.map(c => `
                    <div class="search-result" data-chat="${this.escape(c.id)}">
                        <div><strong>💬 ${this.escape(c.title || 'Conversation')}</strong>
                        <div class="muted">${this.escape(c.summary || '')}</div></div>
                        <span class="match">${this.escape(c.match || mode)}</span>
                    </div>`),
            ].join('');
            host.querySelectorAll('[data-chat]').forEach(el => el.onclick = () => this.openChat(el.dataset.chat));
            host.querySelectorAll('[data-repo]').forEach(el => el.onclick = () => { this.switchTab('repos'); this.pollData(); });
        } catch (error) {
            host.innerHTML = `<div class="muted">⚠️ ${this.escape(error.message || 'Search failed.')}</div>`;
        }
    },
    async pollJobs() {
        if (!this.isSaas) return;
        try {
            const data = await this.fetchJson('/api/jobs');
            const jobs = data.jobs || [];
            const panel = document.getElementById('jobPanel');
            if (!jobs.length) { panel.hidden = true; panel.innerHTML = ''; return; }
            panel.hidden = false;
            const active = jobs.filter(j => j.status === 'pending' || j.status === 'running');
            if (!active.length) { panel.hidden = true; panel.innerHTML = ''; return; }
            panel.innerHTML = '<div class="muted" style="margin-bottom:6px;">Background jobs</div>' + active.slice(0, 5).map(j => {
                const pct = Math.round((Number(j.progress) || 0) * 100);
                return `<div class="job-row">
                    <span>${this.escape(j.kind || 'job')}</span>
                    <span class="muted">${this.escape(j.note || j.status || '')}</span>
                    <div class="bar"><span style="width:${pct}%"></span></div>
                    <span>${pct}%</span>
                </div>`;
            }).join('');
        } catch (error) {
            // jobs endpoint is saas-only; ignore in local mode
        }
    },
    async uploadChatsChunked(sourceType, files) {
        for (const file of files) {
            const CHUNK = 20 * 1024 * 1024; // 20 MB, well under Cloudflare's 100 MB limit
            const init = await this.fetchJson('/api/upload/init', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ filename: file.name, source_type: sourceType }),
            });
            const uploadId = init.upload_id;
            const total = Math.ceil(file.size / CHUNK) || 1;
            document.getElementById('chatStatus').innerText = `⏳ Uploading ${file.name}… 0%`;
            for (let i = 0; i < total; i += 1) {
                const slice = file.slice(i * CHUNK, Math.min((i + 1) * CHUNK, file.size));
                const form = new FormData();
                form.append('upload_id', uploadId);
                form.append('chunk_index', String(i));
                form.append('file', slice, file.name);
                await this.fetchJson('/api/upload/chunk', { method: 'POST', body: form });
                document.getElementById('chatStatus').innerText = `⏳ Uploading ${file.name}… ${Math.round(((i + 1) / total) * 100)}%`;
            }
            const done = await this.fetchJson('/api/upload/complete', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ upload_id: uploadId }),
            });
            document.getElementById('chatStatus').innerText = `✅ Processed ${done.count} chats from ${file.name}.`;
        }
        await this.listChatFiles();
        await this.pollChats();
    },
    escape(value) {
        return String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
    }
};
document.addEventListener('DOMContentLoaded', () => app.init());
