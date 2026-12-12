import katex from 'katex';
import 'katex/dist/katex.min.css';
import type { ComputationCard } from './types';

export function calculationBody(panel: HTMLElement, card?: ComputationCard) {
  panel.replaceChildren();
  panel.hidden = !card;
  if (!card) return;
  const { status, reason } = card.verification;
  const badge = document.createElement('span');
  badge.className = 'computation-badge';
  badge.dataset.status = status;
  badge.textContent = { verified: 'Verified', unverified: 'Unverified', failed: 'Verification failed' }[status];
  badge.title = reason;
  badge.setAttribute('aria-label', badge.textContent + '. ' + reason);
  panel.append(badge);
  if (card.latex && status !== 'failed') {
    const math = document.createElement('div');
    math.className = 'computation-math';
    try {
      katex.render(card.latex, math, { trust: false, strict: 'error', maxExpand: 200, maxSize: 8, output: 'htmlAndMathml' });
      panel.append(math);
    } catch { /* The exact plain-text answer remains visible. */ }
  }
}
