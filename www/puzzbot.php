<?php
require('puzzlebosslib.php');

// Get authenticated username
$username = isset($_SERVER['REMOTE_USER']) ? $_SERVER['REMOTE_USER'] : 'anonymous';

// Get LLM model and system instruction from config
$config = getpbconfig();
$gemini_model = $config->GEMINI_MODEL ?? 'unknown';
$gemini_thinking = trim($config->GEMINI_THINKING_LEVEL ?? 'low');
if ($gemini_thinking === '') { $gemini_thinking = 'default'; }
$gemini_instruction = $config->GEMINI_SYSTEM_INSTRUCTION ?? '';
// Only affects what the About box lists; the runbooks themselves are gated
// server-side in apicall.php and the API.
$is_puzztech = checkpriv("puzztech", getauthenticateduser());
?>
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>PuzzBot - Hunt Assistant</title>
    <script src="./theme.js"></script>
    <link rel="stylesheet" href="./pb-ui.css">
    <!-- Vendored locally (no CDN): markdown renderer + HTML sanitizer -->
    <script src="./marked.min.js"></script>
    <script src="./purify.min.js"></script>
    <script src="https://unpkg.com/vue@3/dist/vue.global.prod.js"></script>
    <script type="module" src="./pb-utils.js"></script>
</head>
<body class="app-page">
    <div class="status-header">
        <h1>PuzzBot - Hunt Assistant</h1>
    </div>

    <?= render_navbar('puzzbot') ?>

    <div id="vue-app">
        <div class="info-box">
            <div class="info-box-header" @click="showAbout = !showAbout">
                <span class="collapse-icon" :class="{ collapsed: !showAbout }">▼</span>
                <h3>About PuzzBot</h3>
            </div>
            <div class="info-box-content" v-show="showAbout">
                <p>I'm an AI assistant that can answer questions about the hunt in natural language.</p>

                <h4>📊 Data I Can Access</h4>
                <ul>
                    <li>All puzzles, rounds, and their statuses</li>
                    <li>Team wiki (puzzle-solving techniques, resources, policies)</li>
                    <li>Puzzle details: answers, tags, sheet counts, comments, locations</li>
                    <li>Solver information: current assignments and puzzle history</li>
                    <li>Hunt statistics: open/solved counts, progress by round</li>
                    <li>How Puzzleboss itself works: its source code, docs and API reference</li>
<?php if ($is_puzztech) { ?>                    <li>Operations runbooks: deploys, scaling, alerts, backups, troubleshooting (puzztech only)</li>
<?php } ?>                </ul>

                <h4>⚙️ Model</h4>
                <p><span class="model-badge"><?php echo htmlentities($gemini_model); ?></span> <span class="text-muted">thinking: <?php echo htmlentities($gemini_thinking); ?></span></p>

                <div class="system-instruction">
                    <details>
                        <summary>📜 System Instruction (click to expand)</summary>
                        <pre><?php echo htmlentities($gemini_instruction); ?></pre>
                    </details>
                </div>
            </div>
        </div>

        <div class="info-box">
            <div class="info-box-header" @click="showExamples = !showExamples">
                <span class="collapse-icon" :class="{ collapsed: !showExamples }">▼</span>
                <h3>Example Queries</h3>
            </div>
            <div class="info-box-content" v-show="showExamples">
                <div class="example-chips">
                    <span class="example-chip" onclick="askExample(this)">What's the hunt status?</span>
                    <span class="example-chip" onclick="askExample(this)">What puzzle should I work on?</span>
                    <span class="example-chip" onclick="askExample(this)">What puzzles have I worked on?</span>
                    <span class="example-chip" onclick="askExample(this)">Which round has the most open puzzles?</span>
                    <span class="example-chip" onclick="askExample(this)">What puzzles are critical?</span>
                    <span class="example-chip" onclick="askExample(this)">How do I solve a cryptic crossword?</span>
                    <span class="example-chip" onclick="askExample(this)">How does BigJimmy decide a puzzle is abandoned?</span>
                </div>
            </div>
        </div>
    </div>

    <div class="info-box" id="chat-box">
        <div class="info-box-header" onclick="toggleChat()">
            <span class="collapse-icon" id="chat-collapse-icon">▼</span>
            <h3>Bot Chat</h3>
        </div>
        <div class="info-box-content" id="chat-content">
            <div class="chat-container" id="chat-container">
            </div>

            <div class="input-area">
                <div class="input-wrapper">
                    <input type="text" id="query-input" placeholder="Ask about puzzles, rounds, solvers..." autocomplete="off">
                    <button id="btn-send" onclick="sendQuery()">Send</button>
                    <button id="btn-new-chat" class="btn-secondary" onclick="newConversation()">New conversation</button>
                </div>
            </div>

            <div class="disclaimers">
                <ul>
                    <li>Warning: this feature is very experimental. It is not guaranteed to be correct, even when constrained to its own limited data sets.</li>
                    <li>PuzzBot remembers this conversation (the last 20 messages) in this browser tab only. Use "New conversation" when you change subject.</li>
                </ul>
            </div>
        </div>
    </div>

    <script>
        const username = <?php echo json_encode($username); ?>;

        // CSRF double-submit token (cookie set by puzzlebosslib.php)
        function pbCsrfToken() {
            const m = document.cookie.match(/(?:^|;\s*)pb_csrf=([^;]*)/);
            return m ? m[1] : '';
        }

        const chatContainer = document.getElementById('chat-container');
        const queryInput = document.getElementById('query-input');
        const sendBtn = document.getElementById('btn-send');

        queryInput.addEventListener('keypress', (e) => {
            if (e.key === 'Enter' && !sendBtn.disabled) {
                sendQuery();
            }
        });

        // The conversation lives here, in the browser: the API keeps no state,
        // so every query carries the earlier turns. sessionStorage keeps it
        // across a reload of this tab.
        const HISTORY_KEY = 'puzzbot-conversation';
        const MAX_HISTORY_MESSAGES = 20;  // matches pbllmlib.MAX_HISTORY_MESSAGES
        let conversation = [];

        function saveConversation() {
            conversation = conversation.slice(-MAX_HISTORY_MESSAGES);
            try {
                sessionStorage.setItem(HISTORY_KEY, JSON.stringify(conversation));
            } catch (e) { /* storage unavailable: the conversation lasts until reload */ }
        }

        function restoreConversation() {
            try {
                const saved = JSON.parse(sessionStorage.getItem(HISTORY_KEY) || '[]');
                if (!Array.isArray(saved)) return;
                conversation = saved.filter(m => m && typeof m.text === 'string'
                    && (m.role === 'user' || m.role === 'assistant'));
            } catch (e) {
                conversation = [];
            }
            conversation.forEach(m => addMessage(m.text, m.role === 'user' ? 'user' : 'bot'));
        }

        function newConversation() {
            conversation = [];
            saveConversation();
            chatContainer.replaceChildren();
            chatContainer.classList.remove('has-messages');
            queryInput.focus();
        }

        function askExample(el) {
            queryInput.value = el.textContent;
            sendQuery();
        }

        function addMessage(text, type) {
            // Show chat container when first message is added
            if (!chatContainer.classList.contains('has-messages')) {
                chatContainer.classList.add('has-messages');
            }

            const msg = document.createElement('div');
            msg.className = 'message ' + type;

            // Format bot messages with markdown, plain text for user messages
            if (type === 'bot') {
                // Sanitize the rendered markdown: LLM output is untrusted
                msg.innerHTML = DOMPurify.sanitize(marked.parse(text));
            } else {
                msg.textContent = text;
            }

            chatContainer.appendChild(msg);
            chatContainer.scrollTop = chatContainer.scrollHeight;
            return msg;
        }
        
        async function sendQuery() {
            const query = queryInput.value.trim();
            if (!query) return;
            
            // Add user message
            addMessage(query, 'user');
            queryInput.value = '';
            
            // Add loading message
            const loadingMsg = addMessage('Thinking', 'loading');
            sendBtn.disabled = true;
            
            try {
                const response = await fetch('apicall.php?apicall=query', {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-PB-CSRF': pbCsrfToken()
                    },
                    body: JSON.stringify({
                        user_id: username,
                        text: query,
                        history: conversation
                    })
                });
                
                const data = await response.json();
                
                // Remove loading message
                loadingMsg.remove();
                
                if (data.status === 'ok' && data.response) {
                    window.onFetchSuccess?.();
                    addMessage(data.response, 'bot');
                    // Only answered questions become part of the conversation
                    conversation.push({ role: 'user', text: query },
                                      { role: 'assistant', text: data.response });
                    saveConversation();
                } else {
                    addMessage('Error: ' + (data.error || 'Unknown error'), 'error');
                }
            } catch (err) {
                loadingMsg.remove();
                if (window.onFetchFailure?.()) return;
                addMessage('Error: ' + err.message, 'error');
            }
            
            sendBtn.disabled = false;
            queryInput.focus();
        }

        restoreConversation();

        // Initialize Vue for collapsible info boxes
        const { createApp } = Vue;
        createApp({
            data() {
                return {
                    showAbout: true,
                    showExamples: true
                }
            }
        }).mount('#vue-app');

        // Toggle chat box collapse (vanilla JavaScript)
        function toggleChat() {
            const content = document.getElementById('chat-content');
            const icon = document.getElementById('chat-collapse-icon');
            if (content.style.display === 'none') {
                content.style.display = 'block';
                icon.classList.remove('collapsed');
            } else {
                content.style.display = 'none';
                icon.classList.add('collapsed');
            }
        }
    </script>
</body>
</html>

