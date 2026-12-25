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
 * A full save starts a new generation, so a log left over from an earlier one
 * no longer matches and is ignored. That makes a crash between the two files
 * safe. Python writes the same format. Assumes a single writer.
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

  /** Return the text of the log, which is empty if there is none. */
  read(): string {
    return readFileIfPresentSync(this.file) ?? '';
  }

  /**
   * Return the saves that `text`, the log just read, holds since full save
   * `generation`, oldest first.
   *
   * An unfinished last line belongs to a save that never completed and is
   * dropped. Any other unreadable line throws.
   */
  replay(text: string, generation: string | undefined, snapshotSize: number): JournalEntry[] {
    this.stop();
    if (generation === undefined) return [];

    const lines = text.split('\n');
    const unfinished = lines.pop();
    if (lines.length === 0) {
      this.start(generation, snapshotSize);
      return [];
    }
    const header = JSON.parse(lines[0]);
    if (typeof header?.generation !== 'string') throw new Error('activity log has no generation');
    if (header.generation !== generation) {
      this.start(generation, snapshotSize);
      return [];
    }
    if (header.version !== '1.0') {
      throw new Error(`unsupported activity log version ${String(header.version)}`);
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
