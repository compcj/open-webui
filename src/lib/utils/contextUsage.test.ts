import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
	captureUsageAnchor,
	estimateRequestTokens,
	estimateUsageGrowth,
	throttleWhileBusy
} from './contextUsage';

describe('throttleWhileBusy', () => {
	beforeEach(() => {
		vi.useFakeTimers();
	});

	afterEach(() => {
		vi.useRealTimers();
	});

	const setup = () => {
		const compute = vi.fn((value: number) => value * 10);
		const applied: number[] = [];
		const throttle = throttleWhileBusy(compute, (value) => applied.push(value), 500);
		return { compute, applied, throttle };
	};

	it('computes at once while idle', () => {
		const { compute, applied, throttle } = setup();
		throttle.run(false, 1);
		throttle.run(false, 2);
		expect(compute).toHaveBeenCalledTimes(2);
		expect(applied).toEqual([10, 20]);
	});

	it('coalesces busy updates and ends with the latest input', () => {
		const { compute, applied, throttle } = setup();
		throttle.run(false, 1);
		for (let value = 2; value <= 50; value += 1) throttle.run(true, value);
		expect(applied).toEqual([10]);

		vi.advanceTimersByTime(500);
		expect(applied).toEqual([10, 500]);
		expect(compute).toHaveBeenCalledTimes(2);

		throttle.run(true, 51);
		vi.advanceTimersByTime(499);
		expect(applied).toEqual([10, 500]);
		vi.advanceTimersByTime(1);
		expect(applied).toEqual([10, 500, 510]);
	});

	it('runs the first busy update without waiting after a quiet period', () => {
		const { applied, throttle } = setup();
		throttle.run(true, 3);
		vi.advanceTimersByTime(0);
		expect(applied).toEqual([30]);
	});

	it('flushes the latest input as soon as it is idle again', () => {
		const { compute, applied, throttle } = setup();
		throttle.run(false, 1);
		throttle.run(true, 2);
		throttle.run(true, 3);
		throttle.run(false, 4);
		expect(applied).toEqual([10, 40]);

		vi.advanceTimersByTime(1000);
		expect(applied).toEqual([10, 40]);
		expect(compute).toHaveBeenCalledTimes(2);
	});

	it('drops pending work on cancel', () => {
		const { applied, throttle } = setup();
		throttle.run(false, 1);
		throttle.run(true, 2);
		throttle.cancel();
		vi.advanceTimersByTime(1000);
		expect(applied).toEqual([10]);
	});
});

describe('captureUsageAnchor', () => {
	it('takes the baseline of the report the estimate counts from, once', () => {
		const usage = { prompt_tokens: 100, completion_tokens: 10 };
		const reply = { id: 'reply', content: 'a'.repeat(400), usage };
		const messages: any[] = [{ id: 'user', content: 'question' }, reply];
		expect(captureUsageAnchor(messages)).toBe(110);

		// Output that arrives after the report counts as growth from the baseline taken above,
		// exactly as when estimateRequestTokens itself saw the report first.
		messages[1] = { ...reply, content: 'a'.repeat(800) };
		expect(captureUsageAnchor(messages)).toBe(110);
		expect(estimateUsageGrowth(messages[1])).toBe(100);
		expect(estimateRequestTokens(messages, '')).toBe(110 + 100);
	});

	it('leaves reports the estimate does not count from to their own first use', () => {
		const earlier = { total_tokens: 5, prompt_tokens: 5 };
		const latest = { prompt_tokens: 50 };
		const messages: any[] = [
			{ id: 'a', content: 'b'.repeat(400), usage: earlier },
			{ id: 'b', content: 'c', usage: latest }
		];
		expect(captureUsageAnchor(messages)).toBe(50);
		// The earlier report gets its baseline only when it is used, as before.
		const grown = { ...messages[0], content: 'b'.repeat(800) };
		expect(estimateUsageGrowth(grown)).toBe(0);
	});

	it('ignores malformed and missing reports', () => {
		const usage = { prompt_tokens: 20 };
		expect(
			captureUsageAnchor([
				{ id: 'old', content: 'x', usage: 77 as any },
				{ id: 'odd', content: 'y', info: { usage: 'unknown' as any } },
				{ id: 'new', content: 'z', usage }
			])
		).toBe(20);
		expect(captureUsageAnchor([{ id: 'odd', content: 'y', usage: 77 as any }])).toBe(0);
		expect(captureUsageAnchor([])).toBe(0);
	});
});
