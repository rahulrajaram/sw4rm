import { rmSync } from 'node:fs';
import { appendFileDurablySync, isMissing, readFileIfPresentSync } from './files.js';

/** One save: removals apply first, then each put record is added or replaced. */
export interface JournalEntry {
  remove: string[];
  put: unknown[];
}

// Small buffers would otherwise be rewritten every few saves.
const MIN_LIMIT_BYTES = 64 * 1024;

/**
 * Append-only log of the activity changes made since the last full save.
 *
 * The first line names the full save it extends; each later line is one save.
 * A full save starts a new generation and names the one it follows. A log of
 * that earlier generation is left over from a crash between the two files, and
 * is ignored. A log of any other generation belongs to a different full save.
 * Python and Rust write the same format. Assumes a single writer.
 */
export class ActivityJournal {
  private generation?: string;
  private size = 0;
  private limit = 0;

  /** `snapshot` is the full save that the log in `file` extends. */
  constructor(private readonly file: string, private readonly snapshot: string) {}

  /** Refuse appends until the next full save. */
  stop(): void {
    this.generation = undefined;
  }

  /** Begin an empty log for the full save that was just written. */
  start(generation: string, snapshotSize: number): void {
    this.generation = generation;
    this.size = 0;
    // Rewriting everything only after the log has grown as large as the
    // snapshot keeps the average cost of a save proportional to the change.
    this.limit = Math.max(snapshotSize, MIN_LIMIT_BYTES);
  }

  /** Durably add one save. Returns false if a full save is needed instead. */
  append(entry: JournalEntry): boolean {
    const generation = this.generation;
    if (generation === undefined || this.size >= this.limit) return false;
    const create = this.size === 0;
    const header = create ? `${JSON.stringify({ generation, version: '1.0' })}\n` : '';
    const text = `${header}${JSON.stringify(entry)}\n`;

    // A failed append may leave half a line, which nothing may follow.
    this.stop();
    try {
      appendFileDurablySync(this.file, text, create, this.snapshot);
    } catch (error) {
      if (isMissing(error)) return false;
      throw error;
    }
    this.generation = generation;
    this.size += Buffer.byteLength(text);
    return true;
  }

  /** The full save that the saved log extends, or null if none is known. */
  generationOnDisk(): string | null {
    const [header] = this.read().split('\n', 1);
    try {
      return JSON.parse(header)?.generation ?? null;
    } catch {
      return null;
    }
  }

  /** Return the text of the log, which is empty if there is none. */
  read(): string {
    return readFileIfPresentSync(this.file) ?? '';
  }

  /**
   * Return the saves that `text`, the log just read, holds since full save
   * `generation`, oldest first.
   *
   * `follows` is the generation before it, or undefined for a snapshot whose
   * writer did not store that. An unfinished last line belongs to a save that
   * never completed and is dropped. An unreadable line, or a log that extends
   * another full save, throws.
   */
  replay(
    text: string, generation: string | undefined, follows: unknown, snapshotSize: number,
  ): JournalEntry[] {
    this.stop();
    const lines = text.split('\n');
    const unfinished = lines.pop();
    const header = lines.length > 0 ? JSON.parse(lines[0]) : undefined;
    if (header !== undefined) {
      if (header?.version !== '1.0') {
        throw new Error(`unsupported activity log version ${String(header?.version)}`);
      }
      if (typeof header.generation !== 'string') throw new Error('activity log has no generation');
    }
    if (generation === undefined || header?.generation !== generation) {
      if (lines.length > 1 && header.generation !== follows && follows !== undefined) {
        throw new Error(`${this.file} holds changes to another snapshot`);
      }
      if (generation !== undefined) this.start(generation, snapshotSize);
      return [];
    }
    const entries = lines.slice(1).map((line) => {
      const entry = JSON.parse(line);
      if (!Array.isArray(entry?.remove) || !Array.isArray(entry?.put)) {
        throw new Error('activity log entry requires remove and put lists');
      }
      return entry as JournalEntry;
    });
    if (!unfinished) {
      this.start(generation, snapshotSize);
      this.size = Buffer.byteLength(text);
    }
    return entries;
  }

  /** Delete the log. */
  clear(): void {
    this.stop();
    rmSync(this.file, { force: true });
  }
}
