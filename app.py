import json
import os
import re
import asyncio
from datetime import datetime, timedelta, time, timezone
import discord
from discord.ext import commands, tasks
from pypinyin import pinyin, Style
from flask import Flask
import threading

# 設定台灣台北時區 (GMT+8)
TAIPEI_TZ = timezone(timedelta(hours=8))

app = Flask(__name__)

@app.route('/')
def home():
    return "Bot is alive!"

def run_dummy_server():
    port = int(os.environ.get("PORT", 10000))
    app.run(host='0.0.0.0', port=port, debug=False, use_reloader=False)

TOKEN = os.environ.get("DISCORD_TOKEN")  

# 💡 每月基準密碼設定表：只需填寫「YYYY-MM」與該月最長那一天的完整密碼
# 程式會自動依照密碼長度，從第 1 天排到最後 1 天（每月 x 日自動取最後 x 碼）
MONTHLY_BASE_TONES = {
    "2026-11": "322411431241213424323144231123",   # 共 30 碼 -> 自動生成 11/01 ~ 11/30
    "2026-12": "1234123412341234123412341234123",  # 共 31 碼 -> 自動生成 12/01 ~ 12/31 (範例，請替換成你的密碼)
    "2027-01": "4321432143214321432143214321432",  # 共 31 碼 -> 自動生成 01/01 ~ 01/31 (範例，請替換成你的密碼)
}

# 自動將上方所有月份展開成每日排程字典
MY_SCHEDULED_TONES = {
    f"{ym}-{day:02d}": full_tone[-day:]
    for ym, full_tone in MONTHLY_BASE_TONES.items()
    for day in range(1, len(full_tone) + 1)
}

if os.environ.get("RENDER"):
    DATA_DIR = os.path.join(os.getcwd(), "data")
    DB_FILE = os.path.join(DATA_DIR, "discord_stats.json")
    os.makedirs(DATA_DIR, exist_ok=True)
else:
    DB_FILE = "discord_stats.json"

db_lock = asyncio.Lock()

def load_all_data():
    if not os.path.exists(DB_FILE):
        return {}
    try:
        with open(DB_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            # 🛡️ 強制防錯：如果最外層不是字典，直接重設
            if not isinstance(data, dict):
                return {}
                
            for cid in list(data.keys()):
                # 🛡️ 確保每個頻道的設定都必須是字典格式，否則強制初始化
                if not isinstance(data[cid], dict):
                    data[cid] = {"enabled": True, "scores": {}}
                    continue
                    
                if "enabled" not in data[cid]:
                    if "name" in data[cid] and "correct" in data[cid]:
                        data[cid] = {"enabled": True, "scores": {}}
                    else:
                        data[cid] = {"enabled": True, "scores": data[cid]}
                        
                # 🛡️ 確保 scores 欄位也一定是字典
                if "scores" not in data[cid] or not isinstance(data[cid]["scores"], dict):
                    data[cid]["scores"] = {}
                    
            return data
    except Exception as e:
        print(f"❌ 讀取資料庫檔案失敗，已自動重設: {e}", flush=True)
        return {}

def save_all_data(data):
    try:
        with open(DB_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
    except Exception as e:
        print(f"❌ 寫入資料庫檔案失敗: {e}", flush=True)

# ─── 機器人本體設定 ───
intents = discord.Intents.default()
intents.message_content = True  
intents.members = True  
bot = commands.Bot(command_prefix=[], intents=intents)

def convert_chinese_to_tone_code(text):
    clean_text = "".join(re.findall(r"[\u4e00-\u9fa5]", text))
    pinyin_list = pinyin(clean_text, style=Style.TONE3, neutral_tone_with_five=True, heteronym=False)
    
    tone_code = ""
    for item in pinyin_list:
        raw_pinyin = str(item).strip()
        match = re.search(r"\d", raw_pinyin)
        tone_code += match.group() if match else "5"
    return tone_code
# 第二部分：自動跨日任務、斜線指令（含頻道管理員特權加分指令）、訊息監聽與啟動設定

# ─── 自動跨日結算任務 (保留 00:00 準點 + 合併訊息 + 429 自動重試) ───
@tasks.loop(time=time(hour=0, minute=0, tzinfo=TAIPEI_TZ))
async def midnight_scheduler():
    now = datetime.now(TAIPEI_TZ)
    yesterday_str = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    today_str = now.strftime("%Y-%m-%d")
    
    # 1. 先加鎖讀取昨日分數並立刻歸零，確保 00:00:01 的新留言不會算進昨天
    async with db_lock:
        db_data = load_all_data()
        channels_to_announce = []
        
        for channel_id_str, config in list(db_data.items()):
            if not isinstance(config, dict) or not config.get("enabled", False):
                continue
                
            yesterday_scores = config.get("scores", {}).copy()
            db_data[channel_id_str]["scores"] = {}
            channels_to_announce.append((channel_id_str, yesterday_scores))
            
        save_all_data(db_data)
        
    # 2. 逐一發送合併後的跨日結算與新題目公告
    for channel_id_str, scores in channels_to_announce:
        channel = bot.get_channel(int(channel_id_str))
        if not channel:
            continue
            
        desc = f"昨天的挑戰已經結束！以下是【{yesterday_str}】最終勝出的前 10 名大師：\n───────────────────\n"
        if scores:
            sorted_stats = sorted(scores.items(), key=lambda x: x[1].get("correct", 0), reverse=True)
            for index, (user_id, info) in enumerate(sorted_stats[:10], start=1):
                desc += f"🥇 第 {index} 名 ｜ {info.get('name', '未知用戶')} ── 💥 成功觸發 **{info.get('correct', 0)}** 次！\n"
        else:
            desc += "😭 昨天竟然沒有人挑戰成功，大家都太害羞了！\n"
            
        if today_str in MY_SCHEDULED_TONES:
            target_tone = MY_SCHEDULED_TONES[today_str]
            desc += f"\n───────────────────\n🚨 **全新一日！今日指定聲調造句挑戰開始！**\n今天的目標聲調密碼是：\n\n➡️ **【 {target_tone} 】**\n\n昨日分數已全面歸零，大家快來搶下今天的第一分吧！"

        embed = discord.Embed(
            title="🏆 每日聲調造句挑戰 ｜ 跨日結算與新題目 🏆",
            description=desc,
            color=0xf1c40f
        )

        # 遇到 Cloudflare 429 阻擋時，自動等待 15 秒並重試（最多 5 次）
        for attempt in range(1, 6):
            try:
                await channel.send(embed=embed)
                await asyncio.sleep(2)
                break
            except discord.HTTPException as e:
                if e.status == 429:
                    print(f"⚠️ 頻道 [{channel_id_str}] 00:00 遭遇限流，等待 15 秒後進行第 {attempt} 次重試...", flush=True)
                    await asyncio.sleep(15)
                else:
                    print(f"❌ 頻道 [{channel_id_str}] 發生其他 HTTP 錯誤: {e}", flush=True)
                    break
            except Exception as e:
                print(f"❌ 頻道 [{channel_id_str}] 跨日自動結算發生未知錯誤: {e}", flush=True)
                break

# ─── 斜線指令 ───
@bot.tree.command(name="listen", description="在此文字頻道開啟每日聲調笑笑偵測功能")
async def start_listening(interaction: discord.Interaction):
    channel_id_str = str(interaction.channel_id)
    async with db_lock:
        db_data = load_all_data()
        
        if channel_id_str in db_data and isinstance(db_data[channel_id_str], dict) and db_data[channel_id_str].get("enabled", False):
            await interaction.response.send_message("ℹ️ 此頻道已經在偵測名單中，無需重複開啟！", ephemeral=True)
            return
            
        db_data[channel_id_str] = {"enabled": True, "scores": {}}
        save_all_data(db_data)
    await interaction.response.send_message("✅ 成功導入頻道！機器人已在此頻道建立獨立本地資料庫！")

@bot.tree.command(name="unlisten", description="停止此文字頻道的聲調偵測功能並清除數據")
async def stop_listening(interaction: discord.Interaction):
    channel_id_str = str(interaction.channel_id)
    async with db_lock:
        db_data = load_all_data()
        
        if channel_id_str in db_data:
            del db_data[channel_id_str]
            save_all_data(db_data)
            await interaction.response.send_message("🗑️ 機器人已取消此頻道的偵測並從本地資料庫卸載數據！")
        else:
            await interaction.response.send_message("❌ 錯誤：此頻道原本就沒有啟用聲調偵測功能。", ephemeral=True)

@bot.tree.command(name="check", description="檢查中文字在機器人眼中的聲調密碼")
@discord.app_commands.describe(text="想要查詢聲調的中文字或句子")
async def check_tone(interaction: discord.Interaction, text: str):
    tone = convert_chinese_to_tone_code(text)
    await interaction.response.send_message(f"🔍 「{text}」在機器人眼中的聲調密碼是：**【 {tone} 】**")

@bot.tree.command(name="leaderboard", description="查看本頻道今日即時挑戰排行榜")
async def leaderboard(interaction: discord.Interaction):
    try:
        # 🛡️ 步驟 1：【必須放在第一行】立刻宣告延遲，確保絕對不會超過 3 秒超時！
        await interaction.response.defer(ephemeral=False)
        
        channel_id_str = str(interaction.channel_id)
        
        # 🛡️ 步驟 2：加鎖安全讀取資料庫
        async with db_lock:
            db_data = load_all_data()
        
        if channel_id_str not in db_data or not isinstance(db_data[channel_id_str], dict) or not db_data[channel_id_str].get("enabled", False):
            await interaction.followup.send("❌ 此頻道尚未啟用聲調偵測功能，請先輸入 `/listen` 啟用。")
            return
            
        scores = db_data[channel_id_str].get("scores", {})
        if not scores:
            await interaction.followup.send("📊 今天新一輪的挑戰還沒有人上榜喔！快來搶頭香！")
            return
        
        # 🛡️ 步驟 3：安全獲取頻道名稱
        channel_name = "本頻道"
        if interaction.channel and hasattr(interaction.channel, "name"):
            channel_name = f"#{interaction.channel.name}"
        elif interaction.guild:
            fetched_channel = interaction.guild.get_channel(interaction.channel_id)
            if fetched_channel:
                channel_name = f"#{fetched_channel.name}"
        
        # 💡 步驟 4：【修正核心】x 是 (user_id, info)，必須用 x[1].get() 才能正確取得分數！
        sorted_stats = sorted(scores.items(), key=lambda x: x[1].get("correct", 0), reverse=True)
        
        leaderboard_text = f"🏆 **【 {channel_name} 今日即時挑戰排行榜 】** 🏆\n"
        leaderboard_text += "（每天 00:00 將會自動結算並重設歸零）\n"
        leaderboard_text += "───────────────────\n"
        
        # 💡 步驟 5：使用安全解包與 .get()，避免因為欄位缺失導致噴錯
        for index, (user_id, info) in enumerate(sorted_stats[:10], start=1):
            user_name = info.get("name", "未知用戶")
            correct_count = info.get("correct", 0)
            leaderboard_text += f"第 {index} 名 ｜ {user_name} ── 💥 今日已觸發 **{correct_count}** 次！\n"
            
        # 🛡️ 步驟 6：因為前面用了 defer()，這裡必須用 followup.send 發送
        await interaction.followup.send(leaderboard_text)

    except Exception as e:
        print(f"❌ /leaderboard 指令執行失敗: {e}", flush=True)
        try:
            # 發生錯誤時，改用 followup.send 回傳
            await interaction.followup.send(f"⚠️ 機器人執行指令時發生內部錯誤：`{str(e)}`")
        except Exception:
            pass

# 🛠️ 頻道管理權限專屬：手動幫指定使用者增加分數指令
@bot.tree.command(name="addscore", description="🛠️ 管理員指令：手動調整此頻道特定使用者的今日造句次數")
@discord.app_commands.describe(user="要調整分數的使用者", count="要增加的次數（可填負數扣分）")
async def add_score(interaction: discord.Interaction, user: discord.User, count: int):
    # 檢查執行者是否擁有「管理頻道 (manage_channels)」權限或「管理員 (administrator)」權限
    user_permissions = interaction.permissions
    if not (user_permissions.manage_channels or user_permissions.administrator):
        await interaction.response.send_message("❌ 拒絕執行：你必須擁有此頻道的「管理頻道」或「管理員」權限才能使用此指令！", ephemeral=True)
        return

    channel_id_str = str(interaction.channel_id)
    async with db_lock:
        db_data = load_all_data()
        
        if channel_id_str not in db_data or not isinstance(db_data[channel_id_str], dict) or not db_data[channel_id_str].get("enabled", False):
            await interaction.response.send_message("❌ 錯誤：此頻道尚未啟用聲調偵測功能，無法補分。", ephemeral=True)
            return
            
        scores = db_data[channel_id_str].get("scores", {})
        target_user_id = str(user.id)
        
        if target_user_id not in scores:
            scores[target_user_id] = {"name": user.name, "correct": 0}
            
        scores[target_user_id]["correct"] += count
        
        if scores[target_user_id]["correct"] < 0:
            scores[target_user_id]["correct"] = 0
            
        db_data[channel_id_str]["scores"] = scores
        save_all_data(db_data)
        
    await interaction.response.send_message(f"🛠️ **【管理員操作】** {interaction.user.mention} 已將 {user.mention} 的分數調整！今日累積次數目前為：**{scores[target_user_id]['correct']}** 次。")

# ─── 訊息監聽 ───
@bot.event
async def on_message(message):
    try:
        if message.author.bot or message.interaction_metadata is not None:
            return

        user_sentence = message.content.strip()
        if user_sentence.startswith("/"):
            return
            
        channel_id_str = str(message.channel.id)
        
        async with db_lock:
            db_data = load_all_data()
            
        if channel_id_str not in db_data or not isinstance(db_data[channel_id_str], dict) or not db_data[channel_id_str].get("enabled", False):
            return  
            
        today_str = datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d")
        if today_str not in MY_SCHEDULED_TONES:
            return
            
        target_tone = MY_SCHEDULED_TONES[today_str]
        user_tone = convert_chinese_to_tone_code(user_sentence)
        
        if len(user_tone) != len(target_tone) or len(user_tone) == 0:
            return
            
        if user_tone == target_tone:
            async with db_lock:
                db_data = load_all_data()
                if channel_id_str not in db_data:
                    return
                scores = db_data[channel_id_str].get("scores", {})
                user_id = str(message.author.id)
                if user_id not in scores:
                    scores[user_id] = {"name": message.author.name, "correct": 0}
                scores[user_id]["correct"] += 1
                
                db_data[channel_id_str]["scores"] = scores
                save_all_data(db_data)
            
            times = scores[user_id]["correct"]
            await message.channel.send(f"**🎉 {message.author.mention} 成功觸發！你今天在此頻道已經講了 {times} 次每日聲調笑話。**")
    except Exception as e:
        print(f"❌ 訊息監聽攔截錯誤: {e}", flush=True)

# ─── 啟動設定 ───
@bot.event
async def setup_hook():
    print("🌐 Discord 已就緒，正在非阻塞啟動背景保活 Flask 網頁伺服器...", flush=True)
    threading.Thread(target=run_dummy_server, daemon=True).start()
    try:
        await bot.tree.sync()
        print("✨ 斜線指令全自動同步成功！", flush=True)
    except Exception as e:
        print(f"❌ 同步斜線指令失敗: {e}", flush=True)

@bot.event
async def on_ready():
    print(f"🤖 機器人 {bot.user.name} 已成功連線至 Discord 網關並正常上線！", flush=True)
    if not midnight_scheduler.is_running():
        midnight_scheduler.start()

async def main():
    async with bot:
        await bot.start(TOKEN)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
