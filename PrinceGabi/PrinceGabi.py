import math
import os
import random
import shutil
import struct
import subprocess
import tempfile
import tkinter as tk
import time
import wave
from pathlib import Path

import yaml


WIDTH, HEIGHT = 900, 540
FLOOR_Y = 440
CHUNK = 600
PLAYER_W, PLAYER_H, CRAWL_H = 30, 48, 24
GRAVITY = 0.65
ENEMY_W, ENEMY_H = 48, 30
TICK_MS = 16
CARROT_BOOST_SECONDS = 15
CARROT_BOOST_MULTIPLIER = 1.2


class PrinceGabi:
	def __init__(self, root):
		self.root = root
		self.config_path = Path(__file__).with_name("config.yaml")
		config = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
		self.config_mtime_ns = self.config_path.stat().st_mtime_ns
		if not isinstance(config, dict) or config.get("platform") not in ("windows", "mac"):
			raise ValueError("Set 'platform' in config.yaml to 'windows' or 'mac'.")
		self.mode = config.get("mode", "fox_rabbit")
		if self.mode not in ("fox_rabbit", "cat_dog"):
			raise ValueError("Set 'mode' in config.yaml to 'fox_rabbit' or 'cat_dog'.")
		self.enemy_enabled = config.get("enemy", True)
		if not isinstance(self.enemy_enabled, bool):
			raise ValueError("Set 'enemy' in config.yaml to true or false.")
		self.player_name, self.enemy_name = {
			"fox_rabbit": ("rabbit", "fox"),
			"cat_dog": ("cat", "dog"),
		}[self.mode]
		self.winsound = None
		if config["platform"] == "windows":
			try:
				import winsound
			except ImportError as exc:
				raise RuntimeError("Windows audio requires winsound. Check config.yaml.") from exc
			self.winsound = winsound
		else:
			self.audio_player = shutil.which("afplay")
			if self.audio_player is None:
				raise RuntimeError("Mac audio requires 'afplay'. Check config.yaml.")
		self.sound_directory = tempfile.TemporaryDirectory(prefix="prince-gabi-")
		self.sound_paths = {}
		self.sound_processes = []
		self.cat_sound_paths = tuple(
			Path(__file__).with_name("SoundFiles") / name
			for name in ("cat01.mp3", "cat02.mp3")
		)
		sounds = ("player_step", "player_jump")
		if self.enemy_name == "fox":
			sounds += ("enemy",)
		for sound in sounds:
			path = Path(self.sound_directory.name) / f"{sound}.wav"
			self.write_sound_file(path, sound)
			self.sound_paths[sound] = str(path)
		root.title("Prince Gabi — Endless Adventure")
		root.resizable(False, False)
		self.canvas = tk.Canvas(root, width=WIDTH, height=HEIGHT, bg="#bfe8f5",
								highlightthickness=0)
		self.canvas.pack()
		self.random = random.Random()
		self.keys = set()
		self.difficulty = 5
		root.bind("<KeyPress>", self.key_down)
		root.bind("<KeyRelease>", self.key_up)
		root.protocol("WM_DELETE_WINDOW", self.close)
		self.reset()
		self.tick()

	def reset(self):
		self.x, self.y = 36.0, FLOOR_Y - PLAYER_H
		self.vy = 0.0
		self.grounded = True
		self.camera = 0.0
		self.distance = 0
		self.chunk_solids = {}
		self.enemy_x = None
		self.enemy_spawn_timer = self.next_enemy_spawn_delay()
		self.enemy_sound_timer = 0
		self.player_step_cooldown = 0
		self.last_player_movement = time.monotonic()
		self.collected_carrots = set()
		self.carrot_boost_until = 0.0
		self.keys.clear()

	def refresh_enemy_setting(self):
		config_mtime_ns = self.config_path.stat().st_mtime_ns
		if config_mtime_ns == self.config_mtime_ns:
			return
		config = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
		if not isinstance(config, dict):
			raise ValueError("config.yaml must contain a mapping.")
		enemy_enabled = config.get("enemy", True)
		if not isinstance(enemy_enabled, bool):
			raise ValueError("Set 'enemy' in config.yaml to true or false.")
		was_enabled = self.enemy_enabled
		self.enemy_enabled = enemy_enabled
		self.config_mtime_ns = config_mtime_ns
		if not enemy_enabled:
			self.enemy_x = None
			self.enemy_sound_timer = 0
		elif not was_enabled:
			self.enemy_spawn_timer = self.next_enemy_spawn_delay()

	def key_down(self, event):
		key = event.keysym.lower()
		self.keys.add(key)
		previous_difficulty = self.difficulty
		if key in ("plus", "kp_add"):
			self.difficulty = min(10, self.difficulty + 1)
		elif key in ("minus", "kp_subtract"):
			self.difficulty = max(1, self.difficulty - 1)
		if (
			self.enemy_enabled
			and self.difficulty != previous_difficulty
			and self.enemy_x is None
		):
			self.enemy_spawn_timer = self.next_enemy_spawn_delay()
		if key == "r":
			self.difficulty = 5
			self.reset()
		if key in ("up", "space") and self.grounded:
			self.vy = -11.5
			self.grounded = False
			self.play_sound("player_jump")

	def key_up(self, event):
		self.keys.discard(event.keysym.lower())

	def write_sound_file(self, path, sound):
		sample_rate = 22050
		durations = {"enemy": 0.34, "player_step": 0.075, "player_jump": 0.13}
		seeds = {"enemy": 71, "player_step": 72, "player_jump": 73}
		rng = random.Random(seeds[sound])
		frame_count = int(sample_rate * durations[sound])
		frames = bytearray()
		phase = 0.0
		for index in range(frame_count):
			time = index / sample_rate
			if sound == "enemy":
				fraction = time / durations[sound]
				envelope = min(fraction / 0.08, 1.0)
				envelope *= min((1 - fraction) / 0.2, 1.0)
				hiss = rng.uniform(-1, 1)
				value = envelope * (
					0.85 * hiss + 0.15 * math.sin(2 * math.pi * 2400 * time)
				) * 0.24
			elif sound == "player_step":
				fraction = time / durations[sound]
				envelope = (1 - fraction) ** 3
				frequency = 170 - 80 * fraction
				phase += 2 * math.pi * frequency / sample_rate
				value = envelope * (
					math.sin(phase) + 0.2 * rng.uniform(-1, 1)
				) * 0.35
			else:
				fraction = time / durations[sound]
				envelope = math.sin(math.pi * fraction) ** 2
				frequency = 300 + 250 * fraction
				phase += 2 * math.pi * frequency / sample_rate
				value = envelope * (
					math.sin(phase) + 0.15 * math.sin(phase * 2)
				) * 0.28
			sample = max(-1.0, min(1.0, value))
			frames.extend(struct.pack("<h", int(sample * 32767)))

		with wave.open(str(path), "wb") as audio_file:
			audio_file.setnchannels(1)
			audio_file.setsampwidth(2)
			audio_file.setframerate(sample_rate)
			audio_file.writeframes(frames)

	def play_sound(self, sound):
		if sound == "enemy" and self.enemy_name == "dog":
			path = Path(__file__).with_name("SoundFiles") / "dog.mp3"
			self.play_external_sound(path)
			return
		if self.winsound is not None:
			self.winsound.PlaySound(
				self.sound_paths[sound], self.winsound.SND_FILENAME | self.winsound.SND_ASYNC
			)
			return
		self.play_external_sound(self.sound_paths[sound])

	def play_external_sound(self, sound_path):
		if self.winsound is not None:
			os.startfile(str(sound_path))
			return
		self.sound_processes = [
			process for process in self.sound_processes if process.poll() is None
		]
		process = subprocess.Popen(
			[self.audio_player, str(sound_path)],
		)
		self.sound_processes.append(process)

	def play_cat_idle_sound(self):
		self.play_external_sound(self.random.choice(self.cat_sound_paths))

	def next_enemy_spawn_delay(self):
		factor = 1 - (self.difficulty - 5) * 0.08
		return self.random.randint(int(600 * factor), int(1000 * factor))

	def enemy_speed(self):
		return 1.2 + (self.difficulty - 1) * 0.22

	def close(self):
		if self.winsound is not None:
			self.winsound.PlaySound(None, 0)
		for process in self.sound_processes:
			process.wait()
		self.sound_directory.cleanup()
		self.root.destroy()

	def solids(self, left, right):
		"""Return step blocks and low ceilings intersecting a world-space range."""
		result = []
		first = max(0, int(left // CHUNK) - 1)
		last = max(0, int(right // CHUNK) + 1)
		for chunk in range(first, last + 1):
			if chunk in self.chunk_solids:
				result.extend(self.chunk_solids[chunk])
				continue

			rng = random.Random(chunk * 9176 + 23)
			base = chunk * CHUNK
			chunk_solids = []
			step_count = rng.choices((1, 2, 3), weights=(2, 6, 2))[0]
			if self.difficulty < 5 and rng.random() > self.difficulty / 5:
				step_count = 1
			step_x = base + rng.randint(100, 108)
			for _ in range(step_count):
				step_width = rng.randint(28, 36)
				step_height = rng.randint(18, 34)
				if rng.random() < 0.18:
					# The tallest blocks stay below the player's roughly 96px jump.
					step_height = rng.randint(52, 70)
				chunk_solids.append((step_x, FLOOR_Y - step_height, step_width,
									 step_height, "step"))
				step_x += step_width + rng.randint(8, 14)

			if self.difficulty > 5 and rng.random() < (self.difficulty - 5) / 5:
				step_x = base + 455
				for _ in range(rng.randint(1, 2)):
					step_width = rng.randint(28, 36)
					step_height = rng.randint(18, 34)
					chunk_solids.append((step_x, FLOOR_Y - step_height, step_width,
										 step_height, "step"))
					step_x += step_width + rng.randint(8, 14)

			roof_chance = 0.75 * self.difficulty / 5
			if rng.random() < roof_chance:
				roof_x = base + rng.randint(280, 300)
				roof_width = rng.randint(70, 90)
				roof_height = rng.randint(30, 42)
				roof_y = FLOOR_Y - CRAWL_H - roof_height
				chunk_solids.append((roof_x, roof_y, roof_width, roof_height, "roof"))
			self.chunk_solids[chunk] = chunk_solids
			result.extend(chunk_solids)
		return result

	def carrots(self, left, right):
		"""Return uncollected hanging carrots in a world-space range."""
		first = max(0, int(left // CHUNK) - 1)
		last = max(0, int(right // CHUNK) + 1)
		return [
			(chunk, chunk * CHUNK + 400, FLOOR_Y - 124)
			for chunk in range(first, last + 1)
			if chunk not in self.collected_carrots
		]

	def player_height(self):
		return CRAWL_H if "down" in self.keys and self.grounded else PLAYER_H

	def tick(self):
		self.refresh_enemy_setting()
		now = time.monotonic()
		speed = 3.2
		if now < self.carrot_boost_until:
			speed *= CARROT_BOOST_MULTIPLIER
		direction = int("right" in self.keys) - int("left" in self.keys)
		height = self.player_height()
		old_x = self.x
		old_y = self.y
		next_x = max(0.0, self.x + direction * speed)

		# The solid starting wall is deliberately too tall to jump over.
		if next_x < 24:
			next_x = 24
		# Block horizontal movement when touching a stair or a roof.
		for bx, by, bw, bh, kind in self.solids(self.x - 20, next_x + PLAYER_W + 20):
			overlaps_x = next_x < bx + bw and next_x + PLAYER_W > bx
			overlaps_y = self.y < by + bh and self.y + height > by
			if overlaps_x and overlaps_y:
				if direction > 0:
					next_x = min(next_x, bx - PLAYER_W)
				elif direction < 0:
					next_x = max(next_x, bx + bw)
		self.x = next_x

		old_bottom = self.y + height
		self.vy += GRAVITY
		next_y = self.y + self.vy
		new_bottom = next_y + height
		self.grounded = False

		if self.vy >= 0 and new_bottom >= FLOOR_Y:
			next_y = FLOOR_Y - height
			self.vy = 0
			self.grounded = True

		# Stair tops and roof undersides use simple rectangle collision.
		for bx, by, bw, bh, kind in self.solids(self.x - 5, self.x + PLAYER_W + 5):
			overlaps_x = self.x < bx + bw and self.x + PLAYER_W > bx
			if not overlaps_x:
				continue
			if self.vy >= 0 and old_bottom <= by + 3 and new_bottom >= by:
				next_y = by - height
				self.vy = 0
				self.grounded = True
			elif self.vy < 0 and self.y >= by + bh - 3 and next_y < by + bh:
				next_y = by + bh
				self.vy = 0
		self.y = next_y

		if self.mode == "cat_dog":
			if self.x != old_x or self.y != old_y:
				self.last_player_movement = now
			elif now - self.last_player_movement >= 5:
				self.play_cat_idle_sound()
				self.last_player_movement = now

		if self.enemy_enabled:
			if self.enemy_x is None:
				self.enemy_spawn_timer -= 1
				if self.enemy_spawn_timer <= 0:
					self.enemy_x = self.camera + WIDTH + 40
					self.enemy_sound_timer = 0
					self.play_sound("enemy")
			else:
				self.enemy_x -= self.enemy_speed()
				sound_interval = 100 if self.enemy_name == "dog" else 50
				self.enemy_sound_timer = (self.enemy_sound_timer + 1) % sound_interval
				if self.enemy_sound_timer == 0:
					self.play_sound("enemy")
				if self.enemy_x + ENEMY_W < self.x - ENEMY_W:
					self.enemy_x = None
					self.enemy_spawn_timer = self.next_enemy_spawn_delay()

		hit_enemy = (
			self.enemy_enabled
			and self.enemy_x is not None
			and self.x < self.enemy_x + ENEMY_W
			and self.x + PLAYER_W > self.enemy_x
			and self.y < FLOOR_Y
			and self.y + height > FLOOR_Y - ENEMY_H
		)
		for chunk, carrot_x, carrot_y in self.carrots(
			self.x - 20, self.x + PLAYER_W + 20
		):
			if (
				self.x < carrot_x + 22
				and self.x + PLAYER_W > carrot_x
				and self.y < carrot_y + 44
				and self.y + height > carrot_y
			):
				self.collected_carrots.add(chunk)
				self.carrot_boost_until = now + CARROT_BOOST_SECONDS

		if hit_enemy:
			self.reset()
			self.draw()
			self.root.after(TICK_MS, self.tick)
			return

		if self.player_step_cooldown > 0:
			self.player_step_cooldown -= 1
		if self.grounded and self.x != old_x and self.player_step_cooldown == 0:
			self.play_sound("player_step")
			self.player_step_cooldown = 12

		self.distance = max(self.distance, int(self.x))
		self.camera = max(0.0, self.x - 300)
		self.draw()
		self.root.after(TICK_MS, self.tick)

	def draw(self):
		c = self.canvas
		c.delete("all")
		c.create_rectangle(0, 0, WIDTH, HEIGHT, fill="#bfe8f5", outline="")
		c.create_oval(730, 45, 800, 115, fill="#ffd45c", outline="")
		c.create_rectangle(0, FLOOR_Y, WIDTH, HEIGHT, fill="#5b9b48", outline="")
		c.create_rectangle(0, FLOOR_Y, WIDTH, FLOOR_Y + 7,
						   fill="#397d3a", outline="")

		for bx, by, bw, bh, kind in self.solids(self.camera, self.camera + WIDTH):
			sx = bx - self.camera
			color = "#95633f" if kind == "step" else "#73513b"
			c.create_rectangle(sx, by, sx + bw, by + bh, fill=color,
							   outline="#563d30", width=2)
			if kind == "roof":
				c.create_rectangle(sx, by + bh, sx + bw, by + bh + 5,
								   fill="#e2bd78", outline="")

		for _, carrot_x, carrot_y in self.carrots(
			self.camera, self.camera + WIDTH
		):
			sx = carrot_x - self.camera
			c.create_line(sx + 11, carrot_y - 42, sx + 11, carrot_y + 2,
						  fill="#568b46", width=3)
			c.create_oval(sx + 1, carrot_y - 8, sx + 11, carrot_y + 1,
						  fill="#58a64d", outline="")
			c.create_oval(sx + 11, carrot_y - 8, sx + 21, carrot_y + 1,
						  fill="#58a64d", outline="")
			c.create_polygon(sx + 5, carrot_y, sx + 17, carrot_y,
							 sx + 14, carrot_y + 27, sx + 11, carrot_y + 36,
							 sx + 8, carrot_y + 27,
							 fill="#f28c28", outline="#be5d1b")

		self.draw_enemy()

		# Impassable wall at the left edge of the world.
		wall_x = -self.camera
		c.create_rectangle(wall_x - 30, 125, wall_x, FLOOR_Y,
						   fill="#68727a", outline="#465159", width=3)
		c.create_text(18, 18, anchor="nw", fill="#24343d",
					  font=("Arial", 13, "bold"),
					  text="← → move    ↑ / Space jump    ↓ crawl    R restart    +/- difficulty")
		c.create_text(18, 40, anchor="nw", fill="#24343d",
					  font=("Arial", 11),
					  text=f"Jump for carrots: +20% {self.player_name} speed for 15s")
		c.create_text(WIDTH - 18, 18, anchor="ne", fill="#24343d",
					  font=("Arial", 13, "bold"),
					  text=f"Distance: {self.distance}   Difficulty: {self.difficulty}/10")
		boost_remaining = self.carrot_boost_until - time.monotonic()
		if boost_remaining > 0:
			c.create_text(WIDTH - 18, 40, anchor="ne", fill="#a34f16",
						  font=("Arial", 11, "bold"),
						  text=f"Carrot boost: {boost_remaining:.1f}s")

		h = self.player_height()
		py = self.y + (PLAYER_H - h if h < PLAYER_H else 0)
		px = self.x - self.camera
		scale_y = h / PLAYER_H

		if self.mode == "fox_rabbit":
			self.draw_rabbit(px, py, scale_y)
		else:
			self.draw_cat(px, py, scale_y)

	def draw_rabbit(self, px, py, scale_y):
		c = self.canvas

		def character_y(offset):
			return py + offset * scale_y

		fur = "#dedde2"
		dark_fur = "#77757d"
		cream = "#fff8ef"
		c.create_oval(px + 1, character_y(32), px + 9, character_y(40),
					  fill=cream, outline=dark_fur)
		c.create_oval(px + 5, character_y(23), px + 26, character_y(42),
					  fill=fur, outline=dark_fur, width=1)
		c.create_line(px + 10, character_y(38), px + 9, character_y(46),
					  fill=fur, width=5)
		c.create_line(px + 21, character_y(38), px + 22, character_y(46),
					  fill=fur, width=5)
		c.create_oval(px + 5, character_y(42), px + 14, character_y(48),
					  fill=cream, outline=dark_fur)
		c.create_oval(px + 18, character_y(42), px + 27, character_y(48),
					  fill=cream, outline=dark_fur)
		c.create_oval(px + 5, character_y(1), px + 13, character_y(23),
					  fill=fur, outline=dark_fur)
		c.create_oval(px + 17, character_y(0), px + 25, character_y(23),
					  fill=fur, outline=dark_fur)
		c.create_oval(px + 7, character_y(4), px + 11, character_y(19),
					  fill="#e99a9d", outline="")
		c.create_oval(px + 19, character_y(3), px + 23, character_y(19),
					  fill="#e99a9d", outline="")
		c.create_oval(px + 3, character_y(13), px + 27, character_y(35),
					  fill=fur, outline=dark_fur, width=1)
		c.create_oval(px + 19, character_y(21), px + 27, character_y(29),
					  fill=cream, outline="")
		c.create_oval(px + 20, character_y(18), px + 23, character_y(22),
					  fill="#343238", outline="")
		c.create_oval(px + 26, character_y(24), px + 28, character_y(26),
					  fill="#e99a9d", outline="")
		c.create_rectangle(px + 24, character_y(27), px + 27,
						   character_y(30), fill="#fffdf8", outline="")
		c.create_line(px + 21, character_y(26), px + 30, character_y(23),
					  fill=dark_fur, width=1)
		c.create_line(px + 21, character_y(28), px + 30, character_y(30),
					  fill=dark_fur, width=1)

	def draw_cat(self, px, py, scale_y):
		c = self.canvas

		def character_y(offset):
			return py + offset * scale_y

		fur = "#d88948"
		dark_fur = "#75462c"
		cream = "#fff0d6"
		c.create_line(px + 9, character_y(34), px + 3, character_y(31),
					  px + 1, character_y(24), px + 4, character_y(19),
					  fill=dark_fur, width=4, smooth=True)
		c.create_oval(px + 5, character_y(23), px + 26, character_y(42),
					  fill=fur, outline=dark_fur)
		c.create_line(px + 10, character_y(38), px + 9, character_y(46),
					  fill=fur, width=5)
		c.create_line(px + 21, character_y(38), px + 22, character_y(46),
					  fill=fur, width=5)
		c.create_oval(px + 5, character_y(42), px + 14, character_y(48),
					  fill=cream, outline=dark_fur)
		c.create_oval(px + 18, character_y(42), px + 27, character_y(48),
					  fill=cream, outline=dark_fur)
		c.create_polygon(px + 4, character_y(18), px + 5, character_y(1),
						 px + 15, character_y(10), fill=fur, outline=dark_fur)
		c.create_polygon(px + 15, character_y(10), px + 25, character_y(1),
						 px + 27, character_y(19), fill=fur, outline=dark_fur)
		c.create_polygon(px + 7, character_y(13), px + 8, character_y(5),
						 px + 13, character_y(11), fill="#e99a9d", outline="")
		c.create_polygon(px + 19, character_y(11), px + 24, character_y(5),
						 px + 24, character_y(14), fill="#e99a9d", outline="")
		c.create_oval(px + 4, character_y(9), px + 27, character_y(32),
					  fill=fur, outline=dark_fur)
		c.create_oval(px + 18, character_y(20), px + 28, character_y(29),
					  fill=cream, outline="")
		c.create_oval(px + 20, character_y(16), px + 23, character_y(20),
					  fill="#292322", outline="")
		c.create_polygon(px + 26, character_y(24), px + 29, character_y(26),
						 px + 26, character_y(28), fill="#e99a9d", outline="")
		c.create_line(px + 23, character_y(25), px + 30, character_y(22),
					  fill=dark_fur, width=1)
		c.create_line(px + 23, character_y(27), px + 30, character_y(30),
					  fill=dark_fur, width=1)

	def draw_enemy(self):
		if not self.enemy_enabled or self.enemy_x is None:
			return
		if self.enemy_name == "fox":
			self.draw_fox()
		else:
			self.draw_dog()

	def draw_fox(self):
		c = self.canvas
		x = self.enemy_x - self.camera
		ground = FLOOR_Y
		fur = "#d96a36"
		dark_fur = "#803b28"
		cream = "#fff0d6"
		c.create_polygon(x + 34, ground - 24, x + 48, ground - 30,
						 x + 45, ground - 12, x + 34, ground - 8,
						 fill=fur, outline=dark_fur)
		c.create_polygon(x + 42, ground - 27, x + 48, ground - 30,
						 x + 45, ground - 19, fill=cream, outline="")
		c.create_oval(x + 12, ground - 28, x + 41, ground - 7,
					  fill=fur, outline=dark_fur, width=1)
		c.create_oval(x + 18, ground - 23, x + 28, ground - 7,
					  fill=cream, outline="")
		c.create_line(x + 19, ground - 12, x + 18, ground,
					  fill=fur, width=4)
		c.create_line(x + 34, ground - 12, x + 35, ground,
					  fill=fur, width=4)
		c.create_polygon(x + 3, ground - 27, x + 5, ground - 43,
						 x + 15, ground - 29, fill=fur, outline=dark_fur)
		c.create_polygon(x + 15, ground - 29, x + 24, ground - 43,
						 x + 27, ground - 27, fill=fur, outline=dark_fur)
		c.create_polygon(x + 5, ground - 30, x + 8, ground - 39,
						 x + 12, ground - 30, fill="#efaa95", outline="")
		c.create_polygon(x + 18, ground - 30, x + 23, ground - 39,
						 x + 24, ground - 29, fill="#efaa95", outline="")
		c.create_polygon(x + 2, ground - 31, x + 21, ground - 32,
						 x + 25, ground - 22, x + 13, ground - 12,
						 x + 1, ground - 19, fill=fur, outline=dark_fur)
		c.create_polygon(x + 1, ground - 22, x + 12, ground - 22,
						 x + 9, ground - 15, x - 5, ground - 18,
						 fill=cream, outline="")
		c.create_oval(x - 5, ground - 20, x - 1, ground - 17,
					  fill="#292322", outline="")
		c.create_oval(x + 8, ground - 27, x + 11, ground - 24,
					  fill="#292322", outline="")
		c.create_line(x + 14, ground - 10, x + 37, ground - 10,
					  fill="#d94b4b", width=2)
		if self.enemy_sound_timer < 20:
			c.create_oval(x - 7, ground - 58, x + 45, ground - 36,
						  fill="#fffdf7", outline=dark_fur)
			c.create_text(x + 19, ground - 47, text="SHHH!",
						  font=("Arial", 8, "bold"), fill="#563d30")

	def draw_dog(self):
		c = self.canvas
		x = self.enemy_x - self.camera
		ground = FLOOR_Y
		fur = "#b87943"
		dark_fur = "#68462f"
		cream = "#f6dfbd"
		c.create_line(x + 38, ground - 22, x + 47, ground - 31,
					  x + 46, ground - 15, fill=dark_fur, width=4, smooth=True)
		c.create_oval(x + 12, ground - 29, x + 41, ground - 7,
					  fill=fur, outline=dark_fur)
		c.create_oval(x + 18, ground - 23, x + 29, ground - 7,
					  fill=cream, outline="")
		c.create_line(x + 20, ground - 12, x + 19, ground,
					  fill=fur, width=4)
		c.create_line(x + 35, ground - 12, x + 36, ground,
					  fill=fur, width=4)
		c.create_polygon(x + 5, ground - 29, x + 1, ground - 40,
						 x + 11, ground - 36, x + 15, ground - 28,
						 fill=dark_fur, outline=dark_fur)
		c.create_polygon(x + 19, ground - 29, x + 27, ground - 41,
						 x + 29, ground - 26, fill=dark_fur, outline=dark_fur)
		c.create_oval(x + 4, ground - 37, x + 27, ground - 14,
					  fill=fur, outline=dark_fur)
		c.create_oval(x - 5, ground - 27, x + 12, ground - 17,
					  fill=cream, outline=dark_fur)
		c.create_oval(x - 7, ground - 26, x - 2, ground - 22,
					  fill="#292322", outline="")
		c.create_oval(x + 10, ground - 30, x + 13, ground - 27,
					  fill="#292322", outline="")
		if self.enemy_sound_timer < 20:
			c.create_oval(x - 8, ground - 58, x + 45, ground - 36,
						  fill="#fffdf7", outline=dark_fur)
			c.create_text(x + 18, ground - 47, text="WOOF!",
						  font=("Arial", 8, "bold"), fill="#563d30")


if __name__ == "__main__":
	window = tk.Tk()
	PrinceGabi(window)
	window.mainloop()
