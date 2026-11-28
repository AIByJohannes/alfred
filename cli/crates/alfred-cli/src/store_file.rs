//! Open history files without following symlinks in any path component.
use std::fs::File;
use std::io::{self, Read, Write};
use std::os::unix::fs::MetadataExt;
use std::path::Path;

#[cfg(unix)]
fn directory(path: &Path, create: bool) -> io::Result<rustix::fd::OwnedFd> {
    use rustix::fs::{open, openat, Mode, OFlags};
    use std::path::Component;
    let directory = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let mut parent = open(
        if path.is_absolute() { "/" } else { "." },
        directory,
        Mode::empty(),
    )?;
    for part in path.components() {
        match part {
            Component::Normal(part) => {
                if create {
                    match rustix::fs::mkdirat(&parent, part, Mode::RWXU) {
                        Ok(()) => rustix::fs::fsync(&parent)?,
                        Err(rustix::io::Errno::EXIST) => {}
                        Err(error) => return Err(error.into()),
                    }
                }
                parent = openat(&parent, part, directory, Mode::empty())?;
            }
            Component::RootDir | Component::CurDir => {}
            _ => return Err(io::ErrorKind::InvalidInput.into()),
        }
    }
    Ok(parent)
}

pub fn entries(path: &Path) -> io::Result<Vec<String>> {
    let directory = directory(path, false)?;
    let mut names = Vec::new();
    for entry in rustix::fs::Dir::read_from(directory)? {
        if let Ok(name) = entry?.file_name().to_str() {
            if !matches!(name, "." | "..") {
                names.push(name.into());
            }
        }
    }
    Ok(names)
}

pub fn create_dir_all(path: &Path) -> io::Result<()> {
    directory(path, true)?;
    Ok(())
}

fn parent(path: &Path) -> io::Result<(rustix::fd::OwnedFd, &std::ffi::OsStr)> {
    let name = path.file_name().ok_or(io::ErrorKind::InvalidInput)?;
    Ok((
        directory(path.parent().ok_or(io::ErrorKind::InvalidInput)?, false)?,
        name,
    ))
}

pub fn open(path: &Path, flags: rustix::fs::OFlags) -> io::Result<File> {
    use rustix::fs::{openat, Mode, OFlags};
    let (parent, name) = parent(path)?;
    let file = File::from(openat(
        parent,
        name,
        flags | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC,
        Mode::RUSR | Mode::WUSR,
    )?);
    let metadata = file.metadata()?;
    if !metadata.is_file() || metadata.nlink() != 1 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "History entry must be a regular file with one link",
        ));
    }
    Ok(file)
}

pub fn read(path: impl AsRef<Path>) -> io::Result<Vec<u8>> {
    let mut bytes = Vec::new();
    open(path.as_ref(), rustix::fs::OFlags::RDONLY)?.read_to_end(&mut bytes)?;
    Ok(bytes)
}

pub fn create(path: &Path, bytes: &[u8]) -> io::Result<()> {
    use rustix::fs::OFlags;
    let mut file = open(path, OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL)?;
    file.write_all(bytes)?;
    file.sync_all()?;
    let (directory, _) = parent(path)?;
    rustix::fs::fsync(directory)?;
    Ok(())
}

pub fn rename(source: &Path, target: &Path) -> io::Result<()> {
    if source.parent() != target.parent() {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    let (directory, source_name) = parent(source)?;
    let target_name = target.file_name().ok_or(io::ErrorKind::InvalidInput)?;
    rustix::fs::renameat(&directory, source_name, &directory, target_name)?;
    rustix::fs::fsync(directory)?;
    Ok(())
}

pub fn remove(path: &Path) -> io::Result<()> {
    let (directory, name) = parent(path)?;
    rustix::fs::unlinkat(&directory, name, rustix::fs::AtFlags::empty())?;
    rustix::fs::fsync(directory)?;
    Ok(())
}
