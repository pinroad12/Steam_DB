-- MySQL Workbench Forward Engineering
-- Test schema: sql/schema_01.sql 과 동일한 구조이며 스키마 이름만 steammate_test 로 변경됨

SET @OLD_UNIQUE_CHECKS=@@UNIQUE_CHECKS, UNIQUE_CHECKS=0;
SET @OLD_FOREIGN_KEY_CHECKS=@@FOREIGN_KEY_CHECKS, FOREIGN_KEY_CHECKS=0;
SET @OLD_SQL_MODE=@@SQL_MODE, SQL_MODE='ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION';

-- -----------------------------------------------------
-- Schema steammate_test
-- -----------------------------------------------------

-- -----------------------------------------------------
-- Schema steammate_test
-- -----------------------------------------------------
CREATE SCHEMA IF NOT EXISTS `steammate_test` DEFAULT CHARACTER SET utf8mb4 ;
USE `steammate_test` ;

-- -----------------------------------------------------
-- Table `steammate_test`.`game`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `steammate_test`.`game` (
  `game_id` INT UNSIGNED NOT NULL,
  `game_name` VARCHAR(500) NOT NULL,
  `release_date` DATE NULL,
  `price` DECIMAL(10,2) NULL,
  `header_image` VARCHAR(2048) NULL,
  `avg_playtime` INT UNSIGNED NULL,
  PRIMARY KEY (`game_id`))
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `steammate_test`.`tag`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `steammate_test`.`tag` (
  `tag_id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
  `tag_name` VARCHAR(100) NOT NULL,
  PRIMARY KEY (`tag_id`),
  UNIQUE INDEX `tag_name_UNIQUE` (`tag_name` ASC) VISIBLE)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `steammate_test`.`genre`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `steammate_test`.`genre` (
  `genre_id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
  `genre_name` VARCHAR(100) NOT NULL,
  PRIMARY KEY (`genre_id`),
  UNIQUE INDEX `genre_name_UNIQUE` (`genre_name` ASC) VISIBLE)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `steammate_test`.`category`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `steammate_test`.`category` (
  `category_id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
  `category_name` VARCHAR(150) NOT NULL,
  PRIMARY KEY (`category_id`),
  UNIQUE INDEX `category_name_UNIQUE` (`category_name` ASC) VISIBLE)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `steammate_test`.`user`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `steammate_test`.`user` (
  `user_id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
  `nickname` VARCHAR(100) NOT NULL,
  `steam_id` VARCHAR(20) NULL,
  `country` CHAR(2) NULL,
  PRIMARY KEY (`user_id`),
  UNIQUE INDEX `steam_id_UNIQUE` (`steam_id` ASC) VISIBLE)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `steammate_test`.`game_genre`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `steammate_test`.`game_genre` (
  `game_id` INT UNSIGNED NOT NULL,
  `genre_id` INT UNSIGNED NOT NULL,
  PRIMARY KEY (`game_id`, `genre_id`),
  INDEX `genre_id_idx` (`genre_id` ASC) VISIBLE,
  CONSTRAINT `fk_game_genre_game`
    FOREIGN KEY (`game_id`)
    REFERENCES `steammate_test`.`game` (`game_id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION,
  CONSTRAINT `fk_game_genre_genre`
    FOREIGN KEY (`genre_id`)
    REFERENCES `steammate_test`.`genre` (`genre_id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `steammate_test`.`game_tag`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `steammate_test`.`game_tag` (
  `game_id` INT UNSIGNED NOT NULL,
  `tag_id` INT UNSIGNED NOT NULL,
  PRIMARY KEY (`game_id`, `tag_id`),
  INDEX `tag_id_idx` (`tag_id` ASC) VISIBLE,
  CONSTRAINT `fk_game_tag_game`
    FOREIGN KEY (`game_id`)
    REFERENCES `steammate_test`.`game` (`game_id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION,
  CONSTRAINT `fk_game_tag_tag`
    FOREIGN KEY (`tag_id`)
    REFERENCES `steammate_test`.`tag` (`tag_id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `steammate_test`.`game_category`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `steammate_test`.`game_category` (
  `game_id` INT UNSIGNED NOT NULL,
  `category_id` INT UNSIGNED NOT NULL,
  PRIMARY KEY (`game_id`, `category_id`),
  INDEX `category_id_idx` (`category_id` ASC) VISIBLE,
  CONSTRAINT `fk_game_category_game`
    FOREIGN KEY (`game_id`)
    REFERENCES `steammate_test`.`game` (`game_id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION,
  CONSTRAINT `fk_game_category_category`
    FOREIGN KEY (`category_id`)
    REFERENCES `steammate_test`.`category` (`category_id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `steammate_test`.`user_game`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `steammate_test`.`user_game` (
  `user_id` INT UNSIGNED NOT NULL,
  `game_id` INT UNSIGNED NOT NULL,
  `playtime_minutes` INT UNSIGNED NOT NULL,
  PRIMARY KEY (`user_id`, `game_id`),
  INDEX `game_id_idx` (`game_id` ASC) VISIBLE,
  CONSTRAINT `fk_user_game_user`
    FOREIGN KEY (`user_id`)
    REFERENCES `steammate_test`.`user` (`user_id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION,
  CONSTRAINT `fk_user_game_game`
    FOREIGN KEY (`game_id`)
    REFERENCES `steammate_test`.`game` (`game_id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


SET SQL_MODE=@OLD_SQL_MODE;
SET FOREIGN_KEY_CHECKS=@OLD_FOREIGN_KEY_CHECKS;
SET UNIQUE_CHECKS=@OLD_UNIQUE_CHECKS;
