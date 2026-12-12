import { ref } from './vue.esm-browser.prod.js'
import Consts from './consts.js'
import { getCsrfToken } from './pb-utils.js'

//
// Shared hint submission form used by both status.php (inside a <dialog>)
// and add-generic.js (inline in the status editing modal).
//
// Props supply the puzzle context and queue size; emits notify the parent
// on submit/cancel so it can close the container and refresh data.
//

export default {
    props: {
        puzzleName: String,
        puzzleId: Number,
        username: String,
        queueSize: Number
    },
    emits: ['submitted', 'cancelled'],
    setup(props, { emit }) {
        const hintText = ref('')
        const error = ref('')

        async function submit() {
            if (!hintText.value.trim()) return
            error.value = ''
            try {
                const resp = await fetch(`${Consts.api}/apicall.php?apicall=hints`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-PB-CSRF': getCsrfToken() },
                    body: JSON.stringify({
                        puzzle_id: props.puzzleId,
                        solver: props.username,
                        request_text: hintText.value.trim()
                    })
                })
                const data = await resp.json().catch(() => ({}))
                if (!resp.ok || data.error) {
                    // e.g. this puzzle already has a hint in the queue
                    error.value = data.error || 'Failed to submit hint request'
                    return
                }
                hintText.value = ''
                emit('submitted')
            } catch (e) {
                console.error('Failed to submit hint:', e)
                error.value = 'Failed to submit hint request'
            }
        }

        return { hintText, error, submit }
    },
    template: `
        <div>
            <h5>Request Hint for {{puzzleName}}</h5>
            <p class="hint-modal-info">
                This will be hint #{{queueSize + 1}} in the queue.
                Describe what you've tried and where you're stuck.
            </p>
            <textarea v-model="hintText" class="hint-textarea" rows="4"
                      placeholder="We have tried... and are stuck on..."></textarea>
            <p v-if="error" class="hint-submit-error">{{ error }}</p>
            <div class="modal-actions">
                <button class="btn-secondary" @click="$emit('cancelled')">Cancel</button>
                <button @click="submit()" :disabled="!hintText.trim()">Add to Queue</button>
            </div>
        </div>
    `
}
