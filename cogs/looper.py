import os
import time

import discord
from discord.ext import commands, tasks

from pyutils import Clogger
from buckets.static_time_bucket import StaticTimeAlert
from mediators.alert_builder import AlertBuilder
from models.alert import Alert, AlertType
from models.app import App
from models.server import Server
from utils import file_helper as fileh
from utils import json_helper as jsonh
from utils import problem_helper as probh
from view.alert_embed import AlertEmbed
from view.problem_embed import ProblemEmbed

WEEKLY_CONTEST_DOW = 6  # Saturday
WEEKLY_CONTEST_HOUR = 22  # 10 PM
WEEKLY_CONTEST_INTERVAL = 2  # 30 minutes

BIWEEKLY_CONTEST_DOW = 0  # Sunday
BIWEEKLY_CONTEST_HOUR = 10  # 10 AM
BIWEEKLY_CONTEST_INTERVAL = 2  # 30 minutes

DAILY_PROBLEM_HOUR = 20  # 8 PM
DAILY_PROBLEM_INTERVAL = 0  # 0 minutes

FORBIDDEN_ALERT_COOLDOWN_SECS = 24 * 60 * 60  # DM the owner about a given broken channel at most once a day
FORBIDDEN_DELETE_AFTER_SECS = 7 * 24 * 60 * 60  # delete a server's config once it's been blocked this long with no successful send
BLOCKED_SERVERS_PATH = os.path.join("data", "blocked_servers.json")  # serverID -> time it was first blocked; survives restarts

def buildAlertRoleNotification(server: Server | None) -> str:
    if server is None or not server.settings.useAlertRole or not server.settings.alertRoleID:
        return ""
    return f"<@&{server.settings.alertRoleID}>"

class Looper(commands.Cog):
    def __init__(self, client: commands.Bot):
        self.client = client 
        self.app: App = client.app
        self.forbiddenReported: dict[int, float] = {}  # channelID -> time of last missing-permissions DM
        self.blockedSince: dict[str, float] = self.loadBlockedSince()  # str(serverID) -> time first blocked

        self.mainloop.start()
        self.updateProblemset.start()
        Clogger.info("Looper cog initialized and loops started.")
    
    @tasks.loop(minutes=1)
    async def mainloop(self) -> None:
        dow = int(time.strftime('%w'))  # 0 = sunday, 6 = saturday
        hour = int(time.strftime('%H'))
        minute = int(time.strftime('%M'))
        
        intervals = [0, 15, 30, 45]  # 0=0, 15=1, 30=2, 45=3. problem intervals are 15 minutes
        if minute not in intervals:
            minInterval = None
        else:
            minInterval = minute // 15

        # FOR TESTING INDIVIDUAL PROBLEMS
        # minute = 0
        # dow = 6
        # hour = 0
        # minInterval = 0
        
        # dow = WEEKLY_CONTEST_DOW
        # hour = WEEKLY_CONTEST_HOUR
        # minInterval = WEEKLY_CONTEST_INTERVAL
        
        # dow = BIWEEKLY_CONTEST_DOW
        # hour = BIWEEKLY_CONTEST_HOUR 
        # minute = 30
        # minInterval = BIWEEKLY_CONTEST_INTERVAL
        
        # hour = DAILY_PROBLEM_HOUR
        # minInterval = DAILY_PROBLEM_INTERVAL

        await self.handleProblemAlerts(dow, hour, minInterval)
        await self.handleContestAlerts(dow, hour, minute)
        await self.handleStaticAlerts(dow, hour, minInterval)
        
    # update the problemset every 48 hours
    @tasks.loop(hours=48)
    async def updateProblemset(self) -> None:
        # scrape new problems
        if not probh.updateProblemSet():
            return 
        Clogger.info("Problem set updated successfully. Reinitializing problem service.")
        self.app.problemService.initProblemSets() # reinitialize the problem service

    @updateProblemset.before_loop
    @mainloop.before_loop
    async def before_loop(self) -> None:
        await self.client.wait_until_ready()

    # without these, an exception that escapes the try/excepts above (e.g. a bug in
    # mainloop's own dow/hour/minute setup, before handleProblemAlerts assigns serverID)
    # would silently stop the loop from ever running again until the bot is restarted.
    @mainloop.error
    async def mainloop_error(self, error: Exception) -> None:
        Clogger.error(f"Unhandled error in Looper mainloop, restarting loop: {str(error)}")
        await self.client.sendErrAlert(f"Unhandled error in Looper mainloop, restarting loop: {str(error)}")
        if not self.mainloop.is_being_cancelled():
            self.mainloop.restart()

    @updateProblemset.error
    async def updateProblemset_error(self, error: Exception) -> None:
        Clogger.error(f"Unhandled error in Looper updateProblemset, restarting loop: {str(error)}")
        await self.client.sendErrAlert(f"Unhandled error in Looper updateProblemset, restarting loop: {str(error)}")
        if not self.updateProblemset.is_being_cancelled():
            self.updateProblemset.restart()

    # sends to a single channel. a missing-permissions error in one server is reported and
    # swallowed so it doesn't abort the alert loop for every server after it.
    # the DM to the owner is throttled per channel so a misconfigured server can't spam it.
    # if a server stays blocked for FORBIDDEN_DELETE_AFTER_SECS, its config is deleted since it clearly isn't being used.
    async def safeSend(self, channel, serverID, alertKind: str, **kwargs) -> bool:
        # the server may have been auto-deleted earlier in this same alert run
        if serverID not in self.app.servers:
            return False
        try:
            await channel.send(**kwargs)
            self.forbiddenReported.pop(channel.id, None)  # permissions fixed; report again if it breaks later
            if self.blockedSince.pop(str(serverID), None) is not None:
                self.saveBlockedSince()
            return True
        except discord.Forbidden as e:
            msg = f"Missing permissions sending {alertKind} alert to channel {channel.id} in server {serverID}: {str(e)}"
            Clogger.warn(msg)
            now = time.time()

            firstBlocked = self.blockedSince.get(str(serverID))
            if firstBlocked is None:
                self.blockedSince[str(serverID)] = now
                self.saveBlockedSince()
            elif now - firstBlocked >= FORBIDDEN_DELETE_AFTER_SECS:
                await self.deleteBlockedServer(serverID, firstBlocked)
                return False

            lastReported = self.forbiddenReported.get(channel.id)
            if lastReported is None or now - lastReported >= FORBIDDEN_ALERT_COOLDOWN_SECS:
                self.forbiddenReported[channel.id] = now
                daysLeft = max(0, (FORBIDDEN_DELETE_AFTER_SECS - (now - self.blockedSince[str(serverID)])) / 86400)
                await self.client.sendErrAlert(msg + f" (further failures for this channel are muted for 24h; server config will be auto-deleted in ~{daysLeft:.1f} days if still blocked)")
            return False

    async def deleteBlockedServer(self, serverID: int, firstBlocked: float) -> None:
        days = (time.time() - firstBlocked) / 86400
        if self.app.synchronizer.deleteServer(serverID):
            self.blockedSince.pop(str(serverID), None)
            self.saveBlockedSince()
            msg = f"Deleted config for server {serverID}: bot has been blocked from posting alerts there for {days:.1f} days."
            Clogger.warn(msg)
        else:
            msg = f"Server {serverID} has been blocked for {days:.1f} days but deleting its config failed. Check the logs."
            Clogger.error(msg)
        await self.client.sendErrAlert(msg)

    def loadBlockedSince(self) -> dict[str, float]:
        data = jsonh.readJSON(BLOCKED_SERVERS_PATH) if fileh.fileExists(BLOCKED_SERVERS_PATH) else None
        return data if isinstance(data, dict) else {}

    def clearBlocked(self, serverID: int) -> None:
        if self.blockedSince.pop(str(serverID), None) is not None:
            self.saveBlockedSince()

    def saveBlockedSince(self) -> None:
        jsonh.writeJSON(BLOCKED_SERVERS_PATH, self.blockedSince)

    async def handleProblemAlerts(self, dow: int, hour: int, minInterval: int | None):
        serverID = None
        try:
            alertBuilder: AlertBuilder = self.app.alertBuilder 
            
            # if we aren't on a proper interval, we don't need to do anything
            if minInterval is None:
                return
            
            alerts = alertBuilder.buildProblemAlerts(dow, hour, minInterval)
            
            if len(alerts) == 0:
                return
            
            Clogger.info("Sending problem alerts to {count} channels".format(count=len(alerts)))
            
            for alert in alerts:
                if not alert.info:
                    raise ValueError(f"Alert has no info: {alert}")
                
                channelID = alert.channelID
                serverID = alert.serverID
                slug = alert.info["slug"]
                pid = int(alert.info["pid"])
                difficulty = alert.info["difficulty"]
                # problem = alert.info["problem"]
                
                server = self.app.servers.get(serverID)
                if server is None:  # e.g. auto-deleted earlier in this run for being blocked too long
                    continue

                problemInfo = None
                if self.app.cacheService.existsInCache(slug):
                    problemInfo = self.app.cacheService.getFromCache(slug)

                if not problemInfo or "data" not in problemInfo or not problemInfo["data"]:
                    problemInfo = await self.app.queryService.getQuestionInfo(slug)
                    if not problemInfo or "data" not in problemInfo or not problemInfo["data"]:
                        raise Exception(f"Failed to fetch problem info for slug: {slug}")

                    self.app.cacheService.cacheProblem(problemInfo) # cache the problem info

                channel = self.client.get_channel(channelID)
                if channel is None:
                    Clogger.warn(f"Channel not found for ID: {channelID} in server {serverID}")
                    continue
                            
                if not server.addActiveProblem(slug, difficulty, pid): # add the problem to the server's active problems. also adds to previous problems
                    raise Exception("Error adding active problem to server's active problems")

                await self.safeSend(channel, serverID, "problem", embed=ProblemEmbed(slug, problemInfo), content=buildAlertRoleNotification(server))  # send the problem embed
        except Exception as e:
            Clogger.error(f"Error in Looper - problem sending: {str(e)} {serverID}")
            await self.client.sendErrAlert(f"Error in Looper - problem sending: {str(e)}")


    async def handleContestAlerts(self, dow: int, hour: int, minute: int):
        HOURS_PER_DAY = 24
        MINS_PER_HOUR = 60
        MINS_PER_INTERVAL = 15
        
        alertBuilder: AlertBuilder = self.app.alertBuilder 
        
        def getContestMinsAway(contestDOW, contestHour, contestInterval):
            # Calculate days away
            daysAway = contestDOW - dow
            if daysAway < 0:
                daysAway += 7

            # Calculate hours away
            hoursAway = contestHour - hour
            if hoursAway < 0:
                daysAway += 1
                hoursAway += HOURS_PER_DAY

            # Calculate minutes away (interval * 15 gives actual minutes)
            contestMinute = contestInterval * MINS_PER_INTERVAL
            minsAway = contestMinute - minute
            if minsAway < 0:
                hoursAway -= 1
                minsAway += MINS_PER_HOUR
                if hoursAway < 0:
                    daysAway -= 1
                    hoursAway += HOURS_PER_DAY

            # Return total minutes (days + hours + minutes)
            return (daysAway * HOURS_PER_DAY * MINS_PER_HOUR + 
                    hoursAway * MINS_PER_HOUR + 
                    minsAway)

        try:
            weeklyContestMinsAway = getContestMinsAway(WEEKLY_CONTEST_DOW, WEEKLY_CONTEST_HOUR, WEEKLY_CONTEST_INTERVAL)
            
            contestInfo = await self.app.queryService.getUpcomingContests()
            contestInfo = contestInfo["data"]["upcomingContests"] if "data" in contestInfo else []
            biweeklyExists = False
            biweeklyInfo = []
            for contest in contestInfo:
                if "Biweekly Contest" in contest["title"]:
                    biweeklyExists = True
                    biweeklyInfo = contest
                    break
            
            # if the time difference is greater than 2 days, then we don't need to send an alert
            # this is to avoid sending alerts for contests that are too far away
            if biweeklyExists:
                biweeklyStartTime = biweeklyInfo["startTime"] # get the UTC time stamp
                currentUTC = int(time.time() * 1000)  # current time in milliseconds
                timeDiff = biweeklyStartTime - currentUTC  # difference in milliseconds
                if timeDiff > 2 * 24 * 60 * 60 * 1000:  # greater than 2 days in ms
                    biweeklyExists = False
            
            biweeklyContestMinsAway = getContestMinsAway(BIWEEKLY_CONTEST_DOW, BIWEEKLY_CONTEST_HOUR, BIWEEKLY_CONTEST_INTERVAL)

            # print(f"Minutes until weekly contest: {weeklyContestMinsAway}")
            # print(f"Minutes until biweekly contest: {biweeklyContestMinsAway}")

            # Notification intervals (in minutes)
            intervals = [
                15,      # 15 mins
                30,      # 30 mins  
                60,      # 1 hr
                120,     # 2 hrs
                360,     # 6 hrs
                720,     # 12 hrs
                1440,    # 1 day
            ]
            
            if weeklyContestMinsAway in intervals:
                Clogger.info("Weekly contest is within an alert interval.")
                alerts = await alertBuilder.buildContestAlerts(weeklyContestMinsAway, AlertType.CONTEST_TIME_AWAY, AlertType.WEEKLY_CONTEST)
                for alert in alerts:
                    if alert.channelID is None:
                        Clogger.warn(f"Alert {alert.alertType} for server {alert.serverID} has no channel ID.")
                        continue
                    
                    channel = self.client.get_channel(alert.channelID)
                    if channel is None:
                        Clogger.warn(f"Channel not found for ID: {alert.channelID} in server {alert.serverID}")
                        continue
                    
                    await self.safeSend(channel, alert.serverID, "contest", embed=AlertEmbed(alert), content=buildAlertRoleNotification(self.app.servers.get(alert.serverID)))
            
            if biweeklyExists and biweeklyContestMinsAway in intervals:
                Clogger.info("Biweekly contest is within an alert interval.")
                alerts = await alertBuilder.buildContestAlerts(biweeklyContestMinsAway, AlertType.CONTEST_TIME_AWAY, AlertType.BIWEEKLY_CONTEST)
                for alert in alerts:
                    if alert.channelID is None:
                        Clogger.warn(f"Alert {alert.alertType} for server {alert.serverID} has no channel ID.")
                        continue
                    
                    channel = self.client.get_channel(alert.channelID)
                    if channel is None:
                        Clogger.warn(f"Channel not found for ID: {alert.channelID} in server {alert.serverID}")
                        continue
                    
                    await self.safeSend(channel, alert.serverID, "contest", embed=AlertEmbed(alert), content=buildAlertRoleNotification(self.app.servers.get(alert.serverID)))
        except Exception as e:
            await self.client.sendErrAlert(f"Error in Looper - contest sending: {str(e)}")

    async def handleStaticAlerts(self, dow: int, hour: int, minInterval: int):
        
        async def sendStaticAlerts(alerts: list[Alert]):
            for alert in alerts:
                if alert.channelID is None:
                    Clogger.warn(f"Alert {alert.alertType} for server {alert.serverID} has no channel ID.")
                    continue
                
                channel = self.client.get_channel(alert.channelID)
                if channel is None:
                    Clogger.warn(f"Channel not found for ID: {alert.channelID} in server {alert.serverID}")
                    continue
                
                await self.safeSend(channel, alert.serverID, "static", embed=AlertEmbed(alert), content=buildAlertRoleNotification(self.app.servers.get(alert.serverID)))
    
        try:
            # alerts happen on either 0min or 30mins which are both intervals
            if minInterval is None:
                return
            
            alertBuilder = self.app.alertBuilder
            
            # leetcode weekly: saturday 10 30 pm
            if dow == WEEKLY_CONTEST_DOW and hour == WEEKLY_CONTEST_HOUR and minInterval == WEEKLY_CONTEST_INTERVAL:
                weeklyAlerts = await alertBuilder.buildStaticAlerts(StaticTimeAlert.WEEKLY_CONTEST)
                await sendStaticAlerts(weeklyAlerts)

            # leetcode biweekly: sunday 10 30 am
            if dow == BIWEEKLY_CONTEST_DOW and hour == BIWEEKLY_CONTEST_HOUR and minInterval == BIWEEKLY_CONTEST_INTERVAL:
                biweeklyAlerts = await alertBuilder.buildStaticAlerts(StaticTimeAlert.BIWEEKLY_CONTEST)
                await sendStaticAlerts(biweeklyAlerts)

            # leetcode daily resets at 8pm
            if hour == DAILY_PROBLEM_HOUR and minInterval == DAILY_PROBLEM_INTERVAL:
                dailyAlerts = await alertBuilder.buildStaticAlerts(StaticTimeAlert.DAILY_PROBLEM)
                await sendStaticAlerts(dailyAlerts)
            
        except Exception as e:
            Clogger.error(f"Error in Looper - static alert sending: {str(e)}")
            await self.client.sendErrAlert(f"Error in Looper - static alert sending: {str(e)}")

async def setup(client: commands.Bot) -> None: 
    await client.add_cog(Looper(client))