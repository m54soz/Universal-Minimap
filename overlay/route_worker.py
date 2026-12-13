"""Private replay worker that prepares route pixels outside Tk's Python process."""
import mmap
import ctypes as ct
import pickle
from pathlib import Path
from queue import Empty, Queue
import struct
import subprocess
import sys
from threading import Event, Lock, Thread
from time import perf_counter, process_time, thread_time
from uuid import uuid4

header=struct.Struct("<I")
maximum=32*1024*1024
worker_ready = ("ready",)

def receive(stream):
    prefix=stream.read(header.size)
    if not prefix:
        raise EOFError("Route raster worker closed")
    length,=header.unpack(prefix)
    if not 0<length<=maximum:
        raise ValueError("Unexpected route worker message length")
    data=stream.read(length)
    if len(data)!=length:
        raise EOFError("Incomplete route worker message")
    return pickle.loads(data)

def send(stream,message):
    data=pickle.dumps(message,protocol=5)
    if not 0<len(data)<=maximum:
        raise ValueError("Unexpected route worker message length")
    stream.write(header.pack(len(data)))
    stream.write(data)
    stream.flush()


def describe_route(route):
    legs = [(leg.points, leg.length, leg.road, leg.guide) for leg in route.legs]
    return route.waypoints, legs, route.length, route.line


class RouteWorker:
    def __init__(self, paint, source, paint_fallback=None):
        self.paint=paint
        self.source=source
        self.paint_fallback_local=paint_fallback
        self.expensive_route=None
        self.expensive_fallback=None
        self.delivered_route=None
        self.child=None
        self.pixels=None
        self.requests=None
        self.exchange_thread=None
        self.ready = Event()
        self.ready_deadline = 0.0
        self.lock=Lock()
        self.closed=False
        self.disabled=False
        self.timeout=1.0
        self.stats={"direct":0,"worker":0,"fallback_direct":0,"fallback_worker":0,
                    "cpu_seconds":0.0,"elapsed_ms":0.0,"launches":0,"failures":0,
                    "warming_draws": 0}

    def is_expensive(self, route):
        return route is not None and (route is self.expensive_route or route is self.expensive_fallback)

    def __call__(self,route,*args):
        if route is not self.expensive_route:
            before=thread_time()
            result=self.paint(route,*args)
            self.stats["direct"]+=1
            if len(route.line)>8192 and thread_time()-before>.018:
                self.expensive_route=route
            return result
        return self.raster("native",route,args) or self.paint(route,*args)

    def paint_fallback(self,image,draw,route,size,center,scale,rotation,guide):
        args=(size,center,scale,rotation,guide)
        if route is self.expensive_route or route is self.expensive_fallback:
            from PIL import Image

            result=self.raster("fallback",route,args)
            if result is not None:
                data,box=result
                if box is not None:
                    x,y,right,bottom=box
                    patch=Image.frombytes("RGBA",(right-x,bottom-y),data)
                    image.paste(patch,(x,y),patch)
                return
        begin=thread_time()
        self.paint_fallback_local(image,draw,route,*args)
        self.stats["fallback_direct"]+=1
        if len(route.line)>8192 and thread_time()-begin>.018:
            self.expensive_fallback=route

    def raster(self,kind,route,args):
        before=perf_counter()
        with self.lock:
            if self.closed or self.disabled:
                return None
            try:
                if self.child is None:
                    self.start(route)
                if not self.ready.is_set():
                    if not self.exchange_thread.is_alive() or self.child.poll() is not None:
                        raise EOFError("Route raster worker closed during startup")
                    if perf_counter() >= self.ready_deadline:
                        raise TimeoutError("Route raster worker startup timed out")
                    # Keep preparing textures in the existing renderer while the
                    # child starts. No route request is queued until it can run.
                    self.stats["warming_draws"] += 1
                    return None
                route_description = None if route is self.delivered_route else describe_route(route)
                reply=Queue(maxsize=1)
                self.requests.put_nowait(((kind,route_description,args),reply))
                answer=reply.get(timeout=self.timeout)
                data,box,cpu=self.read_raster(answer,args[0])
            except (Empty, EOFError, OSError, ValueError, MemoryError, TypeError):
                self.stats["failures"]+=1
                self.disabled=True
                self.stop(terminate=True)
                return None
            self.delivered_route=route
            key="worker" if kind=="native" else "fallback_worker"
            self.stats[key]+=1
            self.stats["cpu_seconds"]=cpu
            self.stats["elapsed_ms"]+=(perf_counter()-before)*1000
            return data,box

    def start(self, route):
        mapping_name=f"UniversalMinimapReplay-{uuid4().hex}"
        self.pixels=mmap.mmap(-1,maximum,tagname=mapping_name)
        executable=Path(sys.executable)
        if executable.name.casefold()=="pythonw.exe" and executable.with_name("python.exe").is_file():
            executable=executable.with_name("python.exe")
        self.child=subprocess.Popen(
            [str(executable),"-E","-s","-B",str(Path(__file__).resolve()),str(self.source),mapping_name],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS)
        self.stats["launches"]+=1
        self.requests=Queue()
        self.ready = Event()
        self.ready_deadline = perf_counter() + 5.0
        self.delivered_route = route
        self.exchange_thread=Thread(target=exchange,args=(self.child,self.requests,self.ready,route),daemon=True,
                                    name="minimap-route-raster-io")
        self.exchange_thread.start()

    def read_raster(self,answer,size):
        if answer is None:
            raise EOFError("Route raster worker closed without a response")
        length,box,cpu,gpu_draws,gpu_aborts=answer
        self.stats["gpu_draws"] = gpu_draws
        self.stats["gpu_aborts"] = gpu_aborts
        if type(length) is not int or not 0<=length<=maximum:
            raise ValueError("Unexpected route pixel count")
        if not length and box is None:
            return None,None,cpu
        if not isinstance(box,tuple) or len(box)!=4 or any(type(edge) is not int for edge in box):
            raise ValueError("Unexpected route raster bounds")
        x,y,right,bottom=box
        width,height=size
        if not (0<=x<right<=width and 0<=y<bottom<=height and (right-x)*(bottom-y)*4==length):
            raise ValueError("Route raster does not fit the requested viewport")
        return self.pixels[:length],box,cpu

    def close(self):
        with self.lock:
            self.closed=True
            self.stop(terminate=False)

    def stop(self,terminate):
        child,self.child=self.child,None
        thread,self.exchange_thread=self.exchange_thread,None
        requests,self.requests=self.requests,None
        pixels,self.pixels=self.pixels,None
        if pixels is not None:
            pixels.close()
        if child is None:
            return
        kill_requested = terminate and child.poll() is None
        if kill_requested:
            child.kill()
        if requests is not None:
            requests.put_nowait(None)
        try:
            child.wait(timeout=.25)
        except subprocess.TimeoutExpired:
            if not kill_requested:
                child.kill()
            try:
                child.wait(timeout=1.)
            except subprocess.TimeoutExpired:
                # Windows can delay signaling the handle after terminating the helper.
                pass
        if thread is not None:
            thread.join(timeout=.25)


def exchange(child,requests,ready,initial_route):
    try:
        try:
            send(child.stdin, describe_route(initial_route))
            if receive(child.stdout) != worker_ready:
                return
        except (EOFError, OSError, ValueError, MemoryError, struct.error, pickle.PickleError):
            return
        ready.set()
        while True:
            task=requests.get()
            if task is None:
                return
            message,reply=task
            try:
                send(child.stdin,message)
                answer=receive(child.stdout)
            except (EOFError,OSError,ValueError,struct.error,pickle.UnpicklingError):
                reply.put(None)
                return
            reply.put(answer)
    finally:
        for stream in (child.stdout,child.stdin):
            try:
                stream.close()
            except OSError:
                pass

def worker(source,mapping_name):
    sys.path.insert(0,source)
    from drift import Leg, Plan
    from render import driving_route_texture, paint_compact_route
    from PIL import Image, ImageDraw
    import native_raster

    def restore_route(description):
        points, legs, length, line = description
        return Plan(points, [Leg(*leg) for leg in legs], length, line)

    with mmap.mmap(-1,maximum,tagname=mapping_name) as pixels:
        try:
            route = restore_route(receive(sys.stdin.buffer))
        except EOFError:
            return
        native_raster.use_hardware_route_worker()
        # Imports and initial geometry yield to the visible HUD. Regular
        # raster work resumes at the normal process priority.
        kernel = ct.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = ct.c_void_p
        kernel.SetPriorityClass.argtypes = (ct.c_void_p, ct.c_ulong)
        kernel.SetPriorityClass.restype = ct.c_int
        if not kernel.SetPriorityClass(kernel.GetCurrentProcess(), subprocess.NORMAL_PRIORITY_CLASS):
            raise ct.WinError(ct.get_last_error())
        send(sys.stdout.buffer, worker_ready)
        while True:
            try:
                kind,description,args=receive(sys.stdin.buffer)
            except EOFError:
                return
            if description is not None:
                route = restore_route(description)
            if kind=="native":
                data,box=driving_route_texture(route,*args)
            else:
                image=Image.new("RGBA",args[0])
                paint_compact_route(image,ImageDraw.Draw(image),route,*args)
                box=image.getbbox()
                data=image.crop(box).tobytes() if box else None
            length=len(data) if data is not None else 0
            if length > maximum:
                raise ValueError("Route raster exceeds replay buffer")
            if length:
                pixels[:length]=data
            send(sys.stdout.buffer,(length,box,process_time(),native_raster.gpu_route_draws,native_raster.gpu_route_aborts))

if __name__=="__main__":
    worker(*sys.argv[1:])
