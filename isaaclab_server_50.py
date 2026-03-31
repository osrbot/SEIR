import argparse
import json
import threading
import time
from queue import Queue, Empty
from typing import Optional

import torch
import numpy as np
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
import uvicorn

# ----------------------------------------------------------------
# 数据模型
# ----------------------------------------------------------------

class RobotCommand(BaseModel):
    """控制指令"""
    command_type: str = Field(
        ..., 
        description="指令类型: joint_position | end_effector_delta | gripper | wait | reset | home"
    )
    target: Optional[list[float]] = Field(
        None, 
        description="目标值。joint_position: 6个关节角度(rad); "
                    "end_effector_delta: [dx, dy, dz] 末端位移增量(m); "
                    "gripper: [1.0]-打开 / [0.0]-关闭"
    )
    duration: Optional[float] = Field(
        None, 
        description="执行持续时间(秒)，用于插值平滑运动，默认立即执行"
    )

class RobotState(BaseModel):
    """机械臂状态"""
    joint_positions: list[float]
    joint_velocities: list[float]
    gripper_position: list[float]
    timestamp: float

class CommandResponse(BaseModel):
    status: str
    message: str
    queue_size: int

# ----------------------------------------------------------------
# 全局共享状态
# ----------------------------------------------------------------

command_queue: Queue = Queue(maxsize=100)
latest_state: dict = {
    "joint_positions": [],
    "joint_velocities": [],
    "gripper_position": [],
    "timestamp": 0.0
}
state_lock = threading.Lock()
robot_config: dict = {} # 启动后填充

# SO-ARM101 默认关节位置 (home pose)
SO_ARM101_HOME = [0.0, 0.0, 0.0, 1.57, 0.0, 0.0]

# ----------------------------------------------------------------
# FastAPI 应用
# ----------------------------------------------------------------

app = FastAPI(title="IsaacLab Robot Server", version="1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/health")
def health():
    return {"status": "ok", "sim_running": True, "timestamp": time.time()}

@app.get("/config")
def get_config():
    """返回机械臂配置，供 OpenClaw Agent 了解能力边界"""
    return robot_config

@app.get("/state", response_model=RobotState)
def get_state():
    with state_lock:
        return RobotState(**latest_state)

@app.post("/command", response_model=CommandResponse)
def send_command(cmd: RobotCommand):
    # --- 校验逻辑 ---
    if cmd.command_type == "joint_position":
        if cmd.target is None or len(cmd.target) != 6:
            raise HTTPException(status_code=400, detail="joint_position 需要 6 个关节角度值")
    
    elif cmd.command_type == "end_effector_delta":
        if cmd.target is None or len(cmd.target) != 3:
            raise HTTPException(status_code=400, detail="end_effector_delta 需要 [dx, dy, dz]")
    
    elif cmd.command_type == "gripper":
        if cmd.target is None or len(cmd.target) != 1:
            raise HTTPException(status_code=400, detail="gripper 需要 [1.0] 打开 或 [0.0] 关闭")
    
    elif cmd.command_type == "wait":
        if cmd.duration is None:
            raise HTTPException(status_code=400, detail="wait 指令需要 duration 参数")
    
    elif cmd.command_type in ["reset", "home"]:
        pass # 无需 target
    
    else:
        raise HTTPException(status_code=400, detail=f"未知 command_type: {cmd.command_type}")

    # --- 入队 ---
    if command_queue.full():
        raise HTTPException(status_code=429, detail="指令队列已满，请稍后再试")
    
    command_queue.put(cmd.model_dump())
    return CommandResponse(
        status="accepted",
        message=f"{cmd.command_type} 指令已入队",
        queue_size=command_queue.qsize()
    )

@app.post("/reset")
def reset_env():
    command_queue.put({"command_type": "reset", "target": None, "duration": None})
    return {"status": "accepted", "message": "重置指令已入队"}

# ----------------------------------------------------------------
# IsaacLab 仿真循环
# ----------------------------------------------------------------

def run_simulation(task_name: str, num_envs: int, headless: bool):
    """
    主仿真循环 - 使用底层 IsaacLab API 创建干净的机械臂场景。
    不使用 ManagerBasedRLEnv (因为它自带有 event/termination manager 导致自动 reset)。
    """
    # --- 初始化 Isaac Sim ---
    from isaaclab.app import AppLauncher
    launcher = AppLauncher(headless=headless)
    simulation_app = launcher.app

    import isaaclab.sim as sim_utils
    from isaaclab.scene import InteractiveScene, InteractiveSceneCfg
    from isaaclab.assets import ArticulationCfg, Articulation
    from isaaclab.sim import SimulationCfg
    from isaaclab.utils import configclass

    # 尝试导入 SO-ARM101 配置
    from isaac_so_arm101.robots.trs_so101.so_arm101 import SO_ARM101_CFG

    @configclass
    class RobotSceneCfg(InteractiveSceneCfg):
        """最简场景: SO-ARM101"""
        env_spacing = 2.5
        robot: ArticulationCfg = SO_ARM101_CFG.replace(
            prim_path="{ENV_REGEX_NS}/Robot"
        )

    # 配置仿真
    sim_cfg = SimulationCfg(dt=1.0 / 120.0)
    sim = sim_utils.SimulationContext(sim_cfg)
    sim.set_camera_view(eye=[2.5, 2.5, 2.5], target=[0.0, 0.0, 0.5])

    # 手动生成地面和灯光
    # 注意: spawn_ground_plane 在 Isaac Sim 5.0 存在兼容问题 (SphereLight/ChangePropertyCommand)
    # 直接用底层 API 创建地面
    import isaacsim.core.utils.prims as prim_utils
    from isaaclab.utils.assets import ISAAC_NUCLEUS_DIR
    ground_usd = f"{ISAAC_NUCLEUS_DIR}/Environments/Grid/default_environment.usd"
    prim_utils.create_prim("/World/GroundPlane", usd_path=ground_usd)

    sim_utils.spawn_light("/World/DomeLight", sim_utils.DomeLightCfg(intensity=2000.0, color=(0.75, 0.75, 0.75)))

    # 创建场景与机器人
    scene = InteractiveScene(RobotSceneCfg(num_envs=num_envs))
    robot = scene["robot"]

    sim.reset()
    
    # 填充机器人配置信息供 API 使用
    global robot_config
    robot_config.update({
        "robot_name": "SO-ARM101",
        "dof": robot.num_joints,
        "home_position": SO_ARM101_HOME,
        "joint_names": robot.joint_names
    })

    # 控制变量初始化
    target_joint_pos = torch.tensor([SO_ARM101_HOME], device=sim.device).repeat(num_envs, 1)
    wait_until = 0.0

    print("[INFO] IsaacLab 仿真循环已启动...")
    
    while simulation_app.is_running():
        # 1. 提取指令
        current_time = time.time()
        if current_time >= wait_until:
            try:
                cmd_data = command_queue.get_nowait()
                ctype = cmd_data["command_type"]
                
                if ctype == "joint_position":
                    target_joint_pos = torch.tensor([cmd_data["target"]], device=sim.device).repeat(num_envs, 1)
                elif ctype == "home":
                    target_joint_pos = torch.tensor([SO_ARM101_HOME], device=sim.device).repeat(num_envs, 1)
                elif ctype == "wait":
                    wait_until = current_time + cmd_data["duration"]
                elif ctype == "reset":
                    sim.reset()
                    scene.reset()
                # 注意：gripper 和 end_effector_delta 的具体 IK/位移逻辑需在此根据需求补全
            except Empty:
                pass

        # 2. 应用控制 (假设为关节位置控制)
        robot.set_joint_position_target(target_joint_pos)
        scene.write_data_to_sim()
        
        # 3. 物理步进
        sim.step()
        scene.update(dt=sim_cfg.dt)

        # 4. 更新全局状态
        with state_lock:
            latest_state.update({
                "joint_positions": robot.data.joint_pos[0].cpu().numpy().tolist(),
                "joint_velocities": robot.data.joint_vel[0].cpu().numpy().tolist(),
                "gripper_position": [0.04], # 示例值
                "timestamp": time.time()
            })

    simulation_app.close()

# ----------------------------------------------------------------
# 入口函数
# ----------------------------------------------------------------

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--task", type=str, default="Isaac-SoArm-101-Lift-v0")
    parser.add_argument("--num_envs", type=int, default=1)
    parser.add_argument("--headless", action="store_true", default=False)
    args = parser.parse_args()

    # 清理可能残留的旧进程占用的端口
    import socket, signal, os
    def _kill_port(port):
        """尝试关闭占用指定端口的旧进程"""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(1)
            result = s.connect_ex(('127.0.0.1', port))
            s.close()
            if result == 0:
                # 端口被占用，尝试用 fuser 杀掉
                os.system(f"fuser -k {port}/tcp >/dev/null 2>&1")
                time.sleep(0.5)
        except Exception:
            pass
    _kill_port(8000)

    # 启动 API 线程
    server_thread = threading.Thread(
        target=lambda: uvicorn.run(app, host="0.0.0.0", port=8000), 
        daemon=True
    )
    server_thread.start()

    # 启动仿真
    run_simulation(args.task, args.num_envs, args.headless)