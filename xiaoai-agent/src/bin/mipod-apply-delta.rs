//! Deployment helper: apply a bounded raw bsdiff stream; caller verifies both SHA256s.
use std::{
    error::Error,
    fs::{File, OpenOptions},
    io::{self, BufWriter, Read, Write},
    os::unix::fs::OpenOptionsExt,
};
fn u64le(r: &mut impl Read) -> io::Result<u64> {
    let mut b = [0; 8];
    r.read_exact(&mut b)?;
    Ok(u64::from_le_bytes(b))
}
fn main() -> Result<(), Box<dyn Error>> {
    let args: Vec<_> = std::env::args().collect();
    if args.len() != 3 || args[1] == args[2] {
        return Err("usage: mipod-apply-delta OLD NEW < raw-patch".into());
    }
    let mut input = io::stdin().lock();
    let mut magic = [0; 4];
    input.read_exact(&mut magic)?;
    if &magic != b"MPD1" {
        return Err("invalid delta header".into());
    }
    let target = u64le(&mut input)?;
    let count = u64le(&mut input)?;
    let dl = u64le(&mut input)?;
    let el = u64le(&mut input)?;
    if target == 0
        || target > 64 * 1024 * 1024
        || count > 1000000
        || dl.checked_add(el) != Some(target)
    {
        return Err("delta exceeds bounds".into());
    }
    let mut controls = Vec::new();
    for _ in 0..count {
        let x = u64le(&mut input)?;
        let y = u64le(&mut input)?;
        let z = u64le(&mut input)? as i64;
        controls.push((x, y, z));
    }
    let mut diff = vec![0; dl as usize];
    input.read_exact(&mut diff)?;
    let mut extra = vec![0; el as usize];
    input.read_exact(&mut extra)?;
    let mut old = Vec::new();
    File::open(&args[1])?
        .take(64 * 1024 * 1024 + 1)
        .read_to_end(&mut old)?;
    if old.len() > 64 * 1024 * 1024 {
        return Err("source too large".into());
    }
    let mut output = BufWriter::new(
        OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o700)
            .open(&args[2])?,
    );
    let (mut oldpos, mut newpos, mut dp, mut ep) = (0i64, 0u64, 0usize, 0usize);
    let mut chunk = vec![0u8; 65536];
    for (x, y, z) in controls {
        if x > target - newpos
            || y > target - newpos - x
            || x > dl - dp as u64
            || y > el - ep as u64
        {
            return Err("corrupt delta length".into());
        }
        let mut n = 0;
        while n < x {
            let size = (x - n).min(chunk.len() as u64) as usize;
            for j in 0..size {
                let p = oldpos
                    .checked_add(n as i64)
                    .and_then(|p| p.checked_add(j as i64))
                    .ok_or("delta offset overflow")?;
                chunk[j] = diff[dp + j].wrapping_add(if p >= 0 && (p as usize) < old.len() {
                    old[p as usize]
                } else {
                    0
                });
            }
            output.write_all(&chunk[..size])?;
            dp += size;
            n += size as u64;
        }
        output.write_all(&extra[ep..ep + y as usize])?;
        ep += y as usize;
        newpos += x + y;
        oldpos = oldpos
            .checked_add(x as i64)
            .and_then(|p| p.checked_add(z))
            .ok_or("delta offset overflow")?;
    }
    if newpos != target || dp as u64 != dl || ep as u64 != el {
        return Err("delta incomplete".into());
    }
    output.flush()?;
    output.get_ref().sync_all()?;
    Ok(())
}
