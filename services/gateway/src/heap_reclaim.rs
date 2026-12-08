//! V3 网关进程的空闲堆页回收。

use std::time::Duration;

use libc::{mallinfo2, malloc_trim};
use tokio::task::spawn_blocking;
use tokio::time::sleep;
use tracing::{debug, warn};

const RECLAIM_INTERVAL: Duration = Duration::from_secs(60);

/// 周期检查分配器，在空闲块多于在用内存时尝试归还空闲页。
/// @return 后台阻塞任务异常退出时结束本任务。
pub(super) async fn run() {
    loop {
        // 每轮完成后再计时，避免繁忙时堆积多个回收任务。
        sleep(RECLAIM_INTERVAL).await;
        let result = spawn_blocking(|| {
            // glibc 在内部同步分配区。两个调用都不接收业务内存的指针。
            let heap = unsafe { mallinfo2() };
            let in_use_bytes = heap.uordblks.saturating_add(heap.hblkhd);
            if heap.fordblks > in_use_bytes {
                let released = unsafe { malloc_trim(0) } != 0;
                debug!(
                    free_bytes = heap.fordblks,
                    in_use_bytes, released, "网关空闲堆页回收完成"
                );
            }
        })
        .await;
        if let Err(error) = result {
            warn!(%error, "网关空闲堆页回收任务异常退出");
            return;
        }
    }
}
