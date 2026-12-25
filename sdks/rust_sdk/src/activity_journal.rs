//! Append-only log of the activity changes made since the last full save.
//!
//! The first line names the full save it extends; each later line is one save.
//! A full save starts a new generation and names the one it follows. A log of
//! that earlier generation is left over from a crash between the two files and is
//! ignored. A log of any other generation belongs to another full save: that is
//! an error. The buffer's lock makes sure that there is a single writer.

use crate::persistence::{beside, sync_directory_of, PersistentActivityRecord};
use serde::{Deserialize, Serialize};
use std::fs::{self, OpenOptions};
use std::io::{self, BufRead, BufReader, ErrorKind, Write};
use std::path::{Path, PathBuf};

/// Small buffers would otherwise be rewritten every few saves.
const MIN_LIMIT_BYTES: usize = 64 * 1024;
const VERSION: &str = "1.0";

#[derive(Serialize, Deserialize)]
struct Header {
    generation: String,
    version: String,
}

/// One save: removals apply first, then each record is added or replaced.
#[derive(Serialize)]
struct NewEntry<'a> {
    remove: &'a [String],
    put: &'a [&'a PersistentActivityRecord],
}

#[derive(Deserialize)]
pub(crate) struct Entry {
    pub remove: Vec<String>,
    pub put: Vec<PersistentActivityRecord>,
}

#[derive(Debug)]
pub(crate) struct ActivityJournal {
    path: PathBuf,
    /// The full save to extend, or `None` if the next save must be a full one.
    generation: Option<String>,
    size: usize,
    limit: usize,
}

impl ActivityJournal {
    pub fn beside(snapshot: &Path) -> Self {
        Self {
            path: beside(snapshot, ".journal"),
            generation: None,
            size: 0,
            limit: 0,
        }
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Refuse appends until the next full save.
    pub fn stop(&mut self) {
        self.generation = None;
    }

    /// Begin an empty log for the full save that was just written.
    pub fn start(&mut self, generation: String, snapshot_size: usize) {
        self.generation = Some(generation);
        self.size = 0;
        // Rewriting everything only after the log has grown as large as the
        // snapshot keeps the average cost of a save proportional to the change.
        self.limit = snapshot_size.max(MIN_LIMIT_BYTES);
    }

    /// Durably add one save. Returns false if a full save is needed instead.
    pub fn append(
        &mut self,
        put: &[&PersistentActivityRecord],
        remove: &[String],
    ) -> io::Result<bool> {
        if self.size >= self.limit {
            return Ok(false);
        }
        // A failed append may leave half a line, which nothing may follow, so
        // the generation is put back only on success.
        let Some(generation) = self.generation.take() else {
            return Ok(false);
        };
        let create = self.size == 0;
        let mut text = String::new();
        if create {
            text += &serde_json::to_string(&Header {
                generation: generation.clone(),
                version: VERSION.to_string(),
            })?;
            text.push('\n');
        }
        text += &serde_json::to_string(&NewEntry { remove, put })?;
        text.push('\n');

        match self.write(&text, create) {
            Err(error) if error.kind() == ErrorKind::NotFound => return Ok(false),
            result => result?,
        }
        self.generation = Some(generation);
        self.size += text.len();
        Ok(true)
    }

    fn write(&self, text: &str, create: bool) -> io::Result<()> {
        let mut options = OpenOptions::new();
        if create {
            options.write(true).create(true).truncate(true);
            #[cfg(unix)]
            std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
        } else {
            options.append(true);
        }
        let mut file = options.open(&self.path)?;
        file.write_all(text.as_bytes())?;
        file.sync_all()?;
        if create {
            sync_directory_of(&self.path)?;
        }
        Ok(())
    }

    /// The full save that the log on disk extends, or `None` if none is known.
    pub fn generation_on_disk(&self) -> io::Result<Option<String>> {
        let file = match fs::File::open(&self.path) {
            Err(error) if error.kind() == ErrorKind::NotFound => return Ok(None),
            file => file?,
        };
        let mut first = Vec::new();
        BufReader::new(file).read_until(b'\n', &mut first)?;
        let header = serde_json::from_slice::<Header>(&first).ok();
        Ok(header.map(|header| header.generation))
    }

    /// Return the saves made since full save `generation`, oldest first.
    /// `follows` is the generation before it.
    ///
    /// An unfinished last line belongs to a save that never completed and is
    /// dropped. Any other unreadable line is an error, and so are saves that
    /// extend another full save.
    pub fn replay(
        &mut self,
        generation: Option<String>,
        follows: Option<String>,
        snapshot_size: usize,
    ) -> io::Result<Vec<Entry>> {
        self.stop();
        let data = match fs::read(&self.path) {
            Err(error) if error.kind() == ErrorKind::NotFound => Vec::new(),
            data => data?,
        };
        let complete = data.iter().rposition(|b| *b == b'\n').map_or(0, |i| i + 1);
        let mut lines = data[..complete]
            .split_inclusive(|b| *b == b'\n')
            .map(|line| &line[..line.len() - 1]);

        let header = lines.next().map(serde_json::from_slice::<Header>);
        let header = header.transpose()?;
        let current = header
            .as_ref()
            .filter(|header| Some(&header.generation) == generation.as_ref());
        let Some(header) = current else {
            let left_over = header.map(|header| header.generation);
            if left_over.is_some() && left_over != follows && lines.next().is_some() {
                return Err(io::Error::new(
                    ErrorKind::InvalidData,
                    "it holds changes to another snapshot; restore that snapshot, or move \
                     the log away to go on without them",
                ));
            }
            if let Some(generation) = generation {
                self.start(generation, snapshot_size);
            }
            return Ok(Vec::new());
        };
        if header.version != VERSION {
            return Err(io::Error::new(
                ErrorKind::InvalidData,
                format!("unsupported activity log version {}", header.version),
            ));
        }
        let entries = lines
            .map(serde_json::from_slice)
            .collect::<Result<Vec<Entry>, _>>()?;
        if complete == data.len() {
            self.start(header.generation.clone(), snapshot_size);
            self.size = data.len();
        }
        Ok(entries)
    }

    /// Delete the log.
    pub fn clear(&mut self) -> io::Result<()> {
        self.stop();
        match fs::remove_file(&self.path) {
            Err(error) if error.kind() != ErrorKind::NotFound => Err(error),
            _ => Ok(()),
        }
    }
}
