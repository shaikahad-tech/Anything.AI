import { create } from 'zustand';
import { api } from '@/api/client';
import type { ChatMessage, Citation } from '@/api/types';

export interface ChatTurn {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  citations: Citation[];
  /** True when the turn carries an error message instead of an answer. */
  failed: boolean;
}

export interface ChatStore {
  holeId: string | null;
  conversationId: string | null;
  turns: ChatTurn[];
  pending: boolean;

  bind: (holeId: string) => void;
  send: (holeId: string, message: string) => Promise<void>;
  clear: () => void;
}

/** `ChatRequest.history` is capped at 20 entries by the Pydantic model. */
const MAX_HISTORY = 20;

let counter = 0;
function nextId(prefix: string): string {
  counter += 1;
  return `${prefix}-${counter}`;
}

export const useChatStore = create<ChatStore>()((set, get) => ({
  holeId: null,
  conversationId: null,
  turns: [],
  pending: false,

  bind(holeId) {
    if (get().holeId === holeId) return;
    set({ holeId, turns: [], conversationId: null, pending: false });
  },

  async send(holeId, message) {
    const trimmed = message.trim();
    if (trimmed.length === 0 || get().pending) return;

    const history: ChatMessage[] = get()
      .turns.filter((turn) => !turn.failed)
      .map((turn) => ({ role: turn.role, content: turn.content }))
      // `ChatRequest.history` is `max_length=20` in models.py; sending the whole
      // transcript makes the API reject the request with a 422 once a
      // conversation runs past ten exchanges.
      .slice(-MAX_HISTORY);

    set({
      pending: true,
      turns: [
        ...get().turns,
        { id: nextId('user'), role: 'user', content: trimmed, citations: [], failed: false },
      ],
    });

    try {
      const response = await api.chat({
        rabbit_hole_id: holeId,
        message: trimmed,
        conversation_id: get().conversationId,
        history,
      });
      set({
        pending: false,
        conversationId: response.conversation_id,
        turns: [
          ...get().turns,
          {
            id: nextId('assistant'),
            role: 'assistant',
            content: response.answer,
            citations: response.citations ?? [],
            failed: false,
          },
        ],
      });
    } catch (caught) {
      set({
        pending: false,
        turns: [
          ...get().turns,
          {
            id: nextId('assistant'),
            role: 'assistant',
            content: caught instanceof Error ? caught.message : 'The question could not be answered.',
            citations: [],
            failed: true,
          },
        ],
      });
    }
  },

  clear() {
    set({ turns: [], conversationId: null, pending: false });
  },
}));
