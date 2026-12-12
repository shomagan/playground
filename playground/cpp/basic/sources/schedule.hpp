#pragma once

#include <ctime>
#include <nlohmann/json.hpp>
#include <string>
#include <vector>

#include "config.hpp"

std::vector<SchedulePoint> parse_schedule(const nlohmann::json &schedule, const std::string &owner);
nlohmann::json scheduled_value(const Space &space);
nlohmann::json scheduled_value(const Space &space, const std::tm &now);
